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

_CONVERSATION_USE: Final = "conversation.use"

LINKS: Final[tuple[RouteLink, ...]] = (
    *links(
        ("conversation.list",), "GET /v1/conversations", "GET /v1/conversations/search", "GET /v1/assistant-folders"
    ),
    *links(("conversation.create",), "POST /v1/conversations", "GET /v1/conversations/new"),
    *links(
        (
            "conversation.rename",
            "conversation.pin",
            "conversation.set-folder",
            "conversation.set-tool-policy",
            "conversation.set-model",
            _CONVERSATION_USE,
        ),
        "PUT /v1/conversations/{conversation_id}",
    ),
    *links(("conversation.decide-tool-call", "assistant.use"), "POST /v1/conversations/{conversation_id}/decisions"),
    *links(
        ("conversation.delete",),
        "DELETE /v1/conversations",
        "DELETE /v1/conversations/{conversation_id}",
        "DELETE /v1/assistant-folders/{assistant_id}",
    ),
    *links(
        ("conversation.read",),
        "GET /v1/conversations/{conversation_id}/events",
        "GET /v1/conversations/{conversation_id}/state",
        "GET /v1/conversations/{conversation_id}/history/{history_index}/{message_index}/export",
        "GET /v1/conversations/{conversation_id}/export",
        "GET /v1/conversations/{conversation_id}",
        "GET /v1/conversations/{conversation_id}/files",
        "GET /v1/conversations/{conversation_id}/stream",
    ),
    *links(
        ("conversation-folder.manage",),
        "POST /v1/conversations/folder",
        "PUT /v1/conversations/folder/{folder:path}",
        "DELETE /v1/conversations/folder/{folder:path}",
        "GET /v1/conversations/folders/list",
    ),
    *links(("conversation-folder.manage", "conversation.set-folder"), "PUT /v1/conversations/folders/move"),
    *links(("conversation.admin-list",), "GET /v1/admin/conversations"),
    *links(("conversation.admin-finish",), "POST /v1/admin/conversations/finish-bulk"),
    *links(("conversation.finish",), "POST /v1/conversations/{conversation_id}/finish"),
    *links(
        ("conversation.edit-history",),
        "DELETE /v1/conversations/{conversation_id}/history",
        "DELETE /v1/conversations/{conversation_id}/history/{history_index}",
        "PUT /v1/conversations/{conversation_id}/history/{history_index}",
    ),
    *links(("conversation.upsert-history",), "PUT /v1/conversations/{conversation_id}/history"),
    *links(
        (_CONVERSATION_USE,),
        "PUT /v1/conversations/{conversation_id}/messages/{history_index}/output",
        "POST /v1/conversations/{conversation_id}/stop",
        "POST /v1/conversations/{conversation_id}/abort",
    ),
    *links(
        (_CONVERSATION_USE, "assistant.use", "data-source.use"), "POST /v1/conversations/{conversation_id}/messages"
    ),
    *links(("speech.recognize",), "POST /v1/speech-recognition"),
    *links(("conversation-analysis.read-status",), "GET /v1/conversation-analysis/status"),
    *links(("conversation.admin-analyze",), "POST /v1/conversation-analysis/trigger"),
    *links(
        ("cost-center.read",),
        "GET /v1/admin/cost-centers",
        "GET /v1/admin/cost-centers/{costCenterId}",
        "GET /v1/admin/cost-centers/{costCenterId}/budget-rollup",
    ),
    *links(
        ("cost-center.manage",),
        "POST /v1/admin/cost-centers",
        "PATCH /v1/admin/cost-centers/{costCenterId}",
        "DELETE /v1/admin/cost-centers/{costCenterId}",
    ),
)
