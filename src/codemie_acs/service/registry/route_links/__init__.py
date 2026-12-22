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

from codemie_acs.service.registry.entries import RouteLink
from codemie_acs.service.registry.route_links import (
    a2a,
    admin,
    analytics,
    assistants,
    conversations,
    data_sources,
    hosted_applications,
    katas,
    models_and_mcp,
    oauth,
    platform,
    platform_features,
    projects,
    schedulers_and_settings,
    skills,
    users,
    workflows,
    workspaces,
)

ROUTE_LINKS: Final[tuple[RouteLink, ...]] = (
    *a2a.LINKS,
    *admin.LINKS,
    *workspaces.LINKS,
    *katas.LINKS,
    *analytics.LINKS,
    *assistants.LINKS,
    *platform.LINKS,
    *conversations.LINKS,
    *platform_features.LINKS,
    *data_sources.LINKS,
    *models_and_mcp.LINKS,
    *projects.LINKS,
    *schedulers_and_settings.LINKS,
    *skills.LINKS,
    *users.LINKS,
    *workflows.LINKS,
    *oauth.LINKS,
    *hosted_applications.LINKS,
)
