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
from codemie_acs.service.registry.route_links.shared import TARGET_DELETE, links

LINKS: Final[tuple[RouteLink, ...]] = (
    *links(("public.read",), "GET /v1/applications", "GET /v1/config"),
    *links(
        ("customer-config.update",),
        "GET /v1/config/declarations",
        "PUT /v1/config/declarations/{component_id}",
        "DELETE /v1/config/declarations/{component_id}",
    ),
    *links(
        ("dynamic-config.manage",),
        "GET /v1/dynamic-config/",
        "POST /v1/dynamic-config/",
        "GET /v1/dynamic-config/{key}",
        "PUT /v1/dynamic-config/{key}",
        "DELETE /v1/dynamic-config/{key}",
    ),
    *links(
        (
            "export.assistant",
            "export.workflow",
            "export.datasource",
            "export.skill",
            "export.category",
            "export.integration",
            "export.personal-integration",
            "integration.read",
        ),
        "GET /v1/export/{kind}/{id}",
    ),
    *links(("conversation.final-feedback",), "POST /v1/conversations/{conversation_id}/feedback"),
    *links(("feedback.read",), "GET /v1/feedback", "GET /v1/feedback/{document_id}"),
    *links(("feedback.write", "conversation.feedback-mark"), "POST /v1/feedback"),
    *links(("feedback.write", "conversation.feedback-mark", "conversation.admin-feedback"), "DELETE /v1/feedback"),
    *links(("file.write",), "POST /v1/files/", "POST /v1/files/bulk", "POST /v1/files/diagram/mermaid"),
    *links(("file.read", "workflow.read", "assistant.read"), "GET /v1/files/{file_name:path}"),
    *links(("oauth-connection.manage",), "POST /v1/google-oauth/initiate", "GET /v1/google-oauth/status/{state}"),
    *links(("public.sign-in",), "GET /v1/google-oauth/callback"),
    *links(
        ("guardrail.read",),
        "GET /v1/guardrails",
        "GET /v1/guardrails/assignments",
        "GET /v1/guardrails/{guardrail_id}",
        "GET /v1/guardrails/{guardrail_id}/assignments",
        "POST /v1/guardrails/{guardrail_id}/apply",
    ),
    *links(
        ("guardrail.manage", *TARGET_DELETE, "project.update"),
        "DELETE /v1/guardrails/{guardrail_id}",
        "PUT /v1/guardrails/{guardrail_id}/assignments",
    ),
    *links(("personal-integration.create",), "POST /v1/ide/config"),
    *links(("virtual-assistant.use",), "POST /v1/ide/inference/virtual"),
    *links(("assistant.use",), "POST /v1/ide/inference/{assistant_id}"),
    *links(("conversation.create",), "POST /v1/ide/virtual/conversations"),
    *links(("conversation.list",), "GET /v1/ide/virtual/conversations/{virtual_assistant_id}"),
    *links(("user.sync-read",), "GET /v1/idp-sync/users", "GET /v1/idp-sync/users/{user_id}"),
    *links(
        ("user.sync",),
        "PUT /v1/idp-sync/users/{user_id}",
        "POST /v1/idp-sync/users/{user_id}/deactivate",
        "PUT /v1/idp-sync/users/{user_id}/projects/{project_name}",
        "DELETE /v1/idp-sync/users/{user_id}/projects/{project_name}",
    ),
)
