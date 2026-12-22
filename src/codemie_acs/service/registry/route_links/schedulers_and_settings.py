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

_RUN_TARGETS: Final = (
    "workflow.use",
    "workflow.manage-runs",
    "assistant.use",
    "assistant.manage-runs",
    "data-source.use",
    "data-source.manage-runs",
)

LINKS: Final[tuple[RouteLink, ...]] = (
    *links(
        ("workflow.read", "assistant.read", "data-source.read"),
        "GET /v1/schedulers",
        "GET /v1/schedulers/filter-options",
    ),
    *links(("trigger-setting.update",), "PATCH /v1/schedulers/{scheduler_id}"),
    *links(
        _RUN_TARGETS,
        "GET /v1/scheduler-runs",
        "GET /v1/scheduler-runs/stats",
        "GET /v1/scheduler-runs/{run_id}",
        "GET /v1/scheduler-runs/{run_id}/logs",
        "DELETE /v1/scheduler-runs/{run_id}",
    ),
    *links(("personal-integration.read", "integration.list", "trigger-setting.read"), "GET /v1/settings"),
    *links(("integration.transfer",), "POST /v1/settings/transfer"),
    *links(("conversation.share-link",), "POST /v1/share/conversations"),
    *links(("conversation.read-by-link",), "GET /v1/share/conversations/{token}"),
    *links(("public.sign-in",), "GET /v1/sharepoint/oauth/callback"),
    *links(
        ("oauth-connection.manage",),
        "POST /v1/sharepoint/oauth/initiate",
        "POST /v1/sharepoint/oauth/device/initiate",
        "POST /v1/sharepoint/oauth/device/poll",
        "GET /v1/sharepoint/oauth/status/{state}",
    ),
)
