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

from codemie.configs import config
from codemie_acs.service.registry.catalog import PERMISSIONS, ROLE_PERMISSIONS
from codemie_acs.service.registry.entries import Registry, SystemAuthorityEntry
from codemie_acs.service.registry.method_tables import METHOD_TABLES
from codemie_acs.service.registry.operations import OPERATIONS
from codemie_acs.service.registry.projections import PROJECTIONS
from codemie_acs.service.registry.proxy_routes import proxy_route_links
from codemie_acs.service.registry.resources import RESOURCES
from codemie_acs.service.registry.roles import ROLES
from codemie_acs.service.registry.route_links import ROUTE_LINKS
from codemie_acs.service.registry.type_rules import TYPE_RULES

SHIPPED_REGISTRY: Final = Registry(
    revision=2,
    permissions=PERMISSIONS,
    operations=OPERATIONS,
    type_rules=TYPE_RULES,
    roles=ROLES,
    role_permissions=ROLE_PERMISSIONS,
    resources=RESOURCES,
    route_links=(*ROUTE_LINKS, *proxy_route_links(config, ROUTE_LINKS)),
    method_tables=METHOD_TABLES,
    projections=PROJECTIONS,
    system_authorities=(SystemAuthorityEntry("registry-sync", ("codemie_acs/service/registry/sync.py",)),),
)
