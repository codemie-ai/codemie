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

_INTEGRATION_USE: Final = "integration.use"
_TRIGGER_SETTING_READ: Final = "trigger-setting.read"

_TOOL_INVOKE: Final = (
    "tool.invoke",
    "tool.invoke-file",
    "tool.invoke-direct",
    "tool.invoke-integration",
    _INTEGRATION_USE,
    "personal-integration.use",
    "data-source.use",
)

LINKS: Final[tuple[RouteLink, ...]] = (
    *links(("tool.read",), "GET /v1/tools", "GET /v1/tools/configs", "GET /v1/tools/{tool_name}/schema"),
    *links(_TOOL_INVOKE, "POST /v1/tools/{tool_name}/invoke"),
    *links(
        ("account.manage",),
        "GET /v1/profile",
        "GET /v1/user",
        "GET /v1/user/data",
        "PUT /v1/user/data",
        "GET /v1/user/reactions",
        "PUT /v1/user/profile",
    ),
    *links(("public.sign-in",), "GET /v1/user/log_out"),
    *links(
        ("user.read",),
        "GET /v1/admin/users",
        "GET /v1/admin/users/{user_id}",
        "GET /v1/admin/users/{user_id}/projects",
    ),
    *links(
        ("user.create", "role.assign-admin", "role.assign-maintainer", "role.assign-legacy-auditor"),
        "POST /v1/admin/users",
    ),
    *links(
        ("user.update", "role.assign-admin", "role.assign-maintainer", "role.assign-legacy-auditor"),
        "PUT /v1/admin/users/{user_id}",
    ),
    *links(
        ("user.update",),
        "GET /v1/admin/users/{user_id}/knowledge-bases",
        "POST /v1/admin/users/{user_id}/knowledge-bases",
        "DELETE /v1/admin/users/{user_id}/knowledge-bases/{kb_name}",
        "PUT /v1/admin/users/{user_id}/projects/{project_name}/default",
        "DELETE /v1/admin/users/{user_id}/projects/{project_name}/default",
    ),
    *links(
        ("user.deactivate",),
        "DELETE /v1/admin/users/{user_id}",
        "POST /v1/admin/users/{user_id}/reactivate",
    ),
    *links(("user.set-password",), "PUT /v1/admin/users/{user_id}/password"),
    *links(("user.remap",), "POST /v1/admin/users/remap"),
    *links(
        ("project.manage-members", "role.assign-project-admin"),
        "POST /v1/admin/users/{user_id}/projects",
        "PUT /v1/admin/users/{user_id}/projects/{project_name}",
        "DELETE /v1/admin/users/{user_id}/projects/{project_name}",
    ),
    *links(("budget.read",), "GET /v1/admin/users/{user_id}/budgets"),
    *links(
        ("budget.manage",),
        "PUT /v1/admin/users/{user_id}/budgets",
        "POST /v1/admin/users/{user_id}/budgets/reset",
        "PUT /v1/admin/users/budgets/bulk",
    ),
    *links(
        ("user-preference.manage",),
        "GET /v1/preferences/{user_id}",
        "PUT /v1/preferences/{user_id}",
        "GET /v1/preferences/{user_id}/favorites/assistants",
        "GET /v1/preferences/{user_id}/favorites/skills",
        "GET /v1/preferences/{user_id}/favorites/workflows",
        "GET /v1/user/profile-settings/{user_id}",
        "PUT /v1/user/profile-settings/{user_id}",
    ),
    *links(("personal-integration.use", _INTEGRATION_USE, _TRIGGER_SETTING_READ), "POST /v1/settings/test/"),
    *links(("personal-integration.read", _TRIGGER_SETTING_READ), "GET /v1/settings/user"),
    *links(
        ("personal-integration.read", _INTEGRATION_USE, _TRIGGER_SETTING_READ),
        "GET /v1/settings/user/available",
    ),
    *links(
        (
            "personal-integration.create",
            "personal-integration.create-llm-key",
            "trigger-setting.create",
            "workflow.update.triggers",
        ),
        "POST /v1/settings/user",
    ),
    *links(("personal-integration.update", *TRIGGER_WRITE), "PUT /v1/settings/user/{setting_id}"),
    *links(("personal-integration.delete", "trigger-setting.delete"), "DELETE /v1/settings/user/{setting_id}"),
)
