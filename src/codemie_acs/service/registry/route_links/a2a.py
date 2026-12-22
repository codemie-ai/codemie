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

_A2A_EXECUTE: Final = (
    "assistant.use",
    "assistant.a2a-send",
    "assistant.a2a-card",
    "a2a-task.read",
    "a2a-task.cancel",
    "assistant.manage-runs",
)

LINKS: Final[tuple[RouteLink, ...]] = (
    *links(("assistant.create", "integration.use"), "GET /v1/a2a/assistants/fetch"),
    *links(_A2A_EXECUTE, "POST /v1/a2a/assistants/{assistant_id}"),
    *links(("a2a.discover", "assistant.read"), "GET /v1/a2a/assistants/{assistant_id}/.well-known/agent-card.json"),
)
