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
from codemie_acs.service.registry.route_links.shared import TRIGGER_WRITE, links

_INTEGRATION_MANAGE_LLM_KEY: Final = "integration.manage-llm-key"

LINKS: Final[tuple[RouteLink, ...]] = (
    *links(
        ("activity-event.read-all-projects", "activity-event.read-project"),
        "GET /v1/projects/{project_instance_id}/activity-events",
        "GET /v1/projects/{project_instance_id}/activity-events/metadata",
    ),
    *links(
        ("budget-group.read",),
        "GET /v1/admin/project-budget-groups",
        "GET /v1/admin/project-budget-groups/{group_id}",
    ),
    *links(
        ("budget-group.manage",),
        "POST /v1/admin/project-budget-groups",
        "DELETE /v1/admin/project-budget-groups/{group_id}",
        "POST /v1/admin/project-budget-groups/{group_id}/rebalance",
        "POST /v1/admin/project-budget-groups/{group_id}/reset",
    ),
    *links(("budget-group.update", "budget-group.update.limits"), "PUT /v1/admin/project-budget-groups/{group_id}"),
    *links(
        ("project-budget.read",),
        "GET /v1/admin/project-budgets",
        "GET /v1/admin/project-budgets/{budget_id}",
        "GET /v1/admin/project-budgets/{budget_id}/members",
    ),
    *links(
        ("project-budget.manage",),
        "POST /v1/admin/project-budgets",
        "PATCH /v1/admin/project-budgets/{budget_id}",
        "DELETE /v1/admin/project-budgets/{budget_id}",
        "POST /v1/admin/project-budgets/{budget_id}/rebalance",
        "POST /v1/admin/project-budgets/{budget_id}/reset",
    ),
    *links(
        ("project-budget.override-member",),
        "POST /v1/admin/project-budgets/member-overrides/bulk",
        "PATCH /v1/admin/project-budgets/{budget_id}/members/{user_id}",
        "DELETE /v1/admin/project-budgets/{budget_id}/members/{user_id}/override",
    ),
    *links(
        ("integration.list", "trigger-setting.read"),
        "GET /v1/settings/project",
        "GET /v1/settings/project/users",
    ),
    *links(
        ("integration.create", _INTEGRATION_MANAGE_LLM_KEY, "trigger-setting.create", "workflow.update.triggers"),
        "POST /v1/settings/project",
    ),
    *links(
        (
            "integration.update",
            "integration.update.credentials",
            "integration.create",
            _INTEGRATION_MANAGE_LLM_KEY,
            "personal-integration.update",
            *TRIGGER_WRITE,
        ),
        "PUT /v1/settings/project/{setting_id}",
    ),
    *links(
        (
            "integration.delete",
            _INTEGRATION_MANAGE_LLM_KEY,
            "personal-integration.delete",
            "trigger-setting.delete",
        ),
        "DELETE /v1/settings/project/{setting_id}",
    ),
    *links(
        (
            "project.read",
            "project.read-all",
            "project.read.cli-analytics",
            "project.read-spending",
            "analytics.read",
        ),
        "GET /v1/projects",
        "GET /v1/projects/{projectName}",
    ),
    *links(("project.create", "project.exceed-limit", "project.update.cli-analytics"), "POST /v1/projects"),
    *links(("project.delete",), "DELETE /v1/projects/{projectName}"),
    *links(
        ("project.update", "project.update.allowed-models", "project.update.cli-analytics"),
        "PATCH /v1/projects/{projectName}",
    ),
    *links(
        ("project.update.allowed-models",),
        "PATCH /v1/projects/{projectName}/allowed-models",
        "DELETE /v1/projects/{projectName}/allowed-models",
    ),
    *links(("project.transfer-ownership",), "PUT /v1/projects/{projectName}/ownership"),
    *links(
        ("project.manage-members", "role.assign-project-admin", "user.update"),
        "POST /v1/projects/{projectName}/assignment",
        "PUT /v1/projects/{projectName}/assignment/{userId}",
        "DELETE /v1/projects/{projectName}/assignment/{userId}",
        "POST /v1/projects/{projectName}/assignments",
        "DELETE /v1/projects/{projectName}/assignments",
        "POST /v1/projects/{projectName}/import-users",
        "POST /v1/projects/{projectName}/import-users/validate",
    ),
    *links(
        ("project.manage-repositories",),
        "GET /v1/projects/{projectName}/repositories",
        "PUT /v1/projects/{projectName}/repositories",
        "DELETE /v1/projects/{projectName}/repositories",
    ),
    *links(
        ("project.manage-model-overrides",),
        "GET /v1/projects/{projectName}/user-model-overrides",
        "POST /v1/projects/{projectName}/user-model-overrides/batch",
        "GET /v1/projects/{projectName}/user-model-overrides/{userId}",
        "PUT /v1/projects/{projectName}/user-model-overrides/{userId}",
        "DELETE /v1/projects/{projectName}/user-model-overrides/{userId}",
    ),
    *links(
        ("provider.read",),
        "GET /v1/providers",
        "GET /v1/providers/datasource_schemas",
        "GET /v1/providers/{provider_id}",
    ),
    *links(
        ("provider.manage",),
        "POST /v1/providers",
        "PUT /v1/providers/{provider_id}",
        "DELETE /v1/providers/{provider_id}",
    ),
    *links(
        ("provisioning.manage-budgets", "provisioning.manage-projects"),
        "PUT /v1/provisioning/projects/{project_name}/budget",
        "PATCH /v1/provisioning/projects/{project_name}/budget",
        "DELETE /v1/provisioning/projects/{project_name}/budget",
    ),
    *links(("provisioning.read-projects",), "GET /v1/provisioning/projects"),
)
