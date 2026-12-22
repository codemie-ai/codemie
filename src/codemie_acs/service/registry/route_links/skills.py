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
from codemie_acs.service.registry.route_links.shared import links, publish
from codemie_acs.vocabulary import ObjectType

LINKS: Final[tuple[RouteLink, ...]] = (
    *links(("skill.list",), "GET /v1/skills", "GET /v1/skills/users", "GET /v1/assistants/{assistant_id}/skills"),
    *links(
        ("skill.read",),
        "GET /v1/skills/config",
        "GET /v1/skills/{skill_id}",
        "GET /v1/skills/{skill_id}/companion-files",
        "GET /v1/skills/{skill_id}/companion-files/content",
        "GET /v1/skills/{skill_id}/export",
        "GET /v1/skills/{skill_id}/assistants",
        "POST /v1/skills/{skill_id}/reactions",
        "DELETE /v1/skills/{skill_id}/reactions",
    ),
    *links(("category.read",), "GET /v1/skills/categories"),
    *links(("skill.create",), "POST /v1/skills", "POST /v1/skills/import", "POST /v1/skills/import-bundle-preview"),
    *links(("skill.update", "skill.share", publish(ObjectType.SKILL)), "PUT /v1/skills/{skill_id}"),
    *links(("skill.delete",), "DELETE /v1/skills/{skill_id}"),
    *links(
        ("skill.use", "assistant.update", "assistant.update.skills"),
        "POST /v1/assistants/{assistant_id}/skills",
        "POST /v1/skills/{skill_id}/assistants/bulk-attach",
    ),
    *links(("assistant.update", "assistant.update.skills"), "DELETE /v1/assistants/{assistant_id}/skills/{skill_id}"),
    *links((publish(ObjectType.SKILL),), "POST /v1/skills/{skill_id}/marketplace/publish"),
    *links(("skill.share",), "POST /v1/skills/{skill_id}/marketplace/unpublish"),
    *links(
        ("generator.use",),
        "POST /v1/skills/generate",
        "POST /v1/skills/refine",
        "POST /v1/skills/instructions/generate",
    ),
    *links(("skill-event.write",), "POST /v1/skills/events"),
    *links(
        ("skill-event.read", "skill-event.read-all"),
        "GET /v1/skills/events",
        "GET /v1/skills/events/stats",
        "GET /v1/skills/events/{skill_slug}/stats",
    ),
)
