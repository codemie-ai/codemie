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
from codemie_acs.service.registry.route_links.shared import SETTING_USE, links, publish
from codemie_acs.vocabulary import ObjectType

_ASSISTANT_READ: Final = "assistant.read"
_ASSISTANT_UPDATE: Final = "assistant.update"
_TOOL_READ: Final = "tool.read"

_ASSISTANT_FIELDS: Final = (
    "assistant.update.system-prompt",
    "assistant.update.model",
    "assistant.update.tools",
    "assistant.update.skills",
    "assistant.update.data-sources",
    "assistant.update.guardrails",
)
_ASSISTANT_WRITE: Final = (
    "assistant.share",
    publish(ObjectType.ASSISTANT),
    "assistant.author-mcp",
    "marketplace.review",
)

LINKS: Final[tuple[RouteLink, ...]] = (
    *links(("assistant.list",), "GET /v1/assistants", "GET /v1/assistants/users"),
    *links((_ASSISTANT_READ,), "GET /v1/assistants/id/{assistant_id}", "GET /v1/assistants/slug/{assistant_slug:path}"),
    *links(("template.read",), "GET /v1/assistants/prebuilt", "GET /v1/assistants/prebuilt/{slug}"),
    *links(("conversation.read",), "GET /v1/assistants/metrics/{conversation_id}"),
    *links(
        ("assistant.use", "conversation.use", "data-source.use"),
        "POST /v1/assistants/{assistant_id}/model",
        "POST /v1/assistants/slug/{assistant_slug:path}/model",
    ),
    *links(("virtual-assistant.use",), "POST /v1/assistants/virtual/model"),
    *links(
        ("assistant.use",),
        "POST /v1/assistants/{assistant_id}/evaluate",
        "POST /v1/assistants/{assistant_id}/model/tool-call/resume",
        "POST /v1/assistants/{assistant_id}/health",
    ),
    *links(
        ("generator.use",),
        "POST /v1/assistants/generate",
        "POST /v1/assistants/prompt/generate",
        "POST /v1/assistants/refine",
        "POST /v1/assistants/system-prompt/validate",
    ),
    *links(("generator.use", _TOOL_READ), "POST /v1/assistants/mcp/test"),
    *links(("assistant.create", *_ASSISTANT_WRITE), "POST /v1/assistants"),
    *links((_ASSISTANT_UPDATE, *_ASSISTANT_FIELDS, *_ASSISTANT_WRITE), "PUT /v1/assistants/{assistant_id}"),
    *links(("assistant.delete",), "DELETE /v1/assistants/{assistant_id}"),
    *links(
        ("assistant.share",),
        "GET /v1/assistants/{assistant_id}/sharable-users",
        "POST /v1/assistants/{assistant_id}/share",
        "DELETE /v1/assistants/{assistant_id}/share",
        "POST /v1/assistants/{assistant_id}/marketplace/unpublish",
    ),
    *links((_ASSISTANT_READ,), "GET /v1/assistants/{assistant_id}/shared-with"),
    *links(
        (publish(ObjectType.ASSISTANT), "marketplace.review"),
        "POST /v1/assistants/{assistant_id}/marketplace/publish",
        "POST /v1/assistants/{assistant_id}/marketplace/publish/gate-check",
        "POST /v1/assistants/{assistant_id}/marketplace/publish/validate",
    ),
    *links(
        (_ASSISTANT_READ,),
        "POST /v1/assistants/{assistant_id}/reactions",
        "DELETE /v1/assistants/{assistant_id}/reactions",
        "GET /v1/assistants/{assistant_id}/versions",
        "GET /v1/assistants/{assistant_id}/versions/{version_number}",
        "GET /v1/assistants/{assistant_id}/versions/{version1}/compare/{version2}",
    ),
    *links(
        (_ASSISTANT_UPDATE, *_ASSISTANT_FIELDS),
        "POST /v1/assistants/{assistant_id}/versions/{version_number}/rollback",
    ),
    *links(
        (_TOOL_READ,),
        "GET /v1/assistants/builtin_subagents",
        "GET /v1/assistants/context",
        "GET /v1/assistants/hedgeable_tools",
        "GET /v1/assistants/plugin_tools",
        "GET /v1/assistants/tools",
    ),
    *links((_TOOL_READ, _ASSISTANT_UPDATE, "skill.update"), "POST /v1/assistants/mcp_tools"),
    *links(
        ("mapping.manage", *SETTING_USE),
        "GET /v1/assistants/{assistant_id}/users/mapping",
        "POST /v1/assistants/{assistant_id}/users/mapping",
    ),
    *links(
        ("mapping.manage",),
        "GET /v1/assistants/{assistant_id}/users/prompt-variables",
        "POST /v1/assistants/{assistant_id}/users/prompt-variables",
    ),
)
