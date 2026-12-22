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

_WORKSPACE_READ: Final = ("workspace.use", "conversation.read")

LINKS: Final[tuple[RouteLink, ...]] = (
    *links(("workspace.create",), "POST /v1/workspaces"),
    *links(("workspace.use",), "GET /v1/workspaces"),
    *links(
        _WORKSPACE_READ,
        "GET /v1/workspaces/conversations/{conversation_id}",
        "GET /v1/workspaces/{workspace_id}/files",
        "PUT /v1/workspaces/{workspace_id}/files",
        "DELETE /v1/workspaces/{workspace_id}/files",
        "GET /v1/workspaces/{workspace_id}/files/content",
        "GET /v1/workspaces/{workspace_id}/files/download",
        "GET /v1/workspaces/{workspace_id}/files/download-all",
        "POST /v1/workspaces/{workspace_id}/files/edit",
        "GET /v1/workspaces/{workspace_id}/files/grep",
    ),
    *links(("workspace.execute-script", "workspace.script-tool"), "POST /v1/workspaces/{workspace_id}/execute"),
)
