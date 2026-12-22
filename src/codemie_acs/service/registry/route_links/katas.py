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
    *links(("ai-kata.read",), "GET /v1/katas/tags", "GET /v1/katas/roles", "GET /v1/katas/{kata_id}"),
    *links(("ai-kata.read", "ai-kata.manage"), "GET /v1/katas"),
    *links(
        ("ai-kata.manage",),
        "POST /v1/katas",
        "PUT /v1/katas/{kata_id}",
        "POST /v1/katas/{kata_id}/publish",
        "POST /v1/katas/{kata_id}/unpublish",
        "POST /v1/katas/{kata_id}/archive",
        "DELETE /v1/katas/{kata_id}",
    ),
    *links(
        ("ai-kata.take",),
        "POST /v1/katas/{kata_id}/reactions",
        "DELETE /v1/katas/{kata_id}/reactions",
        "GET /v1/katas/leaderboard",
        "GET /v1/katas/progress/my",
        "POST /v1/katas/{kata_id}/complete",
        "GET /v1/katas/{kata_id}/progress",
        "POST /v1/katas/{kata_id}/start",
    ),
)
