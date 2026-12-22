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
from codemie_acs.service.registry.route_links.shared import links

LINKS: Final[tuple[RouteLink, ...]] = (
    *links(("activity-event.read",), "GET /v1/admin/activity-events", "GET /v1/admin/activity-events/filter-options"),
    *links(("project.read-all",), "GET /v1/admin/applications"),
    *links(("project.admin-create",), "POST /v1/admin/application"),
    *links(("conversation.admin-read",), "GET /v1/admin/users/{user_id}/conversations/{conversation_id}"),
    *links(("conversation.admin-feedback",), "PUT /v1/admin/users/{user_id}/conversations/{conversation_id}/feedback"),
    *links(("speech.read-config",), "GET /v1/speech/config"),
    *links(("marketplace.reindex",), "POST /v1/admin/marketplace/reindex"),
    *links(
        ("llm-model.manage",),
        "GET /v1/admin/llm/reload",
        "POST /v1/admin/llm/retire",
        "POST /v1/admin/llm/retire/bulk",
        "GET /v1/admin/llm/default",
        "PUT /v1/admin/llm/default",
        "DELETE /v1/admin/llm/default",
        "GET /v1/admin/llm/status",
        "PUT /v1/admin/llm/{base_name}/status",
        "POST /v1/admin/llm/status/bulk",
    ),
    *links(("workflow.resync-mcp-rows",), "POST /v1/admin/workflows/resync-mcp-rows"),
)
