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
from codemie_acs.service.registry.route_links.shared import SETTING_USE, TARGET_DELETE, links, publish
from codemie_acs.vocabulary import ObjectType

_WORKFLOW_USE: Final = "workflow.use"

LINKS: Final[tuple[RouteLink, ...]] = (
    *links(
        ("vendor.read", *SETTING_USE),
        "GET /v1/vendors/{origin}/{entity}",
        "GET /v1/vendors/{origin}/{entity}/settings",
        "GET /v1/vendors/{origin}/{entity}/{vendor_entity_id}",
        "GET /v1/vendors/{origin}/{entity}/{vendor_entity_id}/aliases",
        "GET /v1/vendors/{origin}/{entity}/{vendor_entity_id}/endpoints",
        "GET /v1/vendors/{origin}/{entity}/{vendor_entity_id}/versions",
        "GET /v1/vendors/{origin}/{entity}/{vendor_entity_id}/{importable_entity_detail}",
    ),
    *links(
        ("vendor.import", "assistant.create", "workflow.create", "data-source.create"),
        "POST /v1/vendors/{origin}/{entity}",
    ),
    *links(
        ("vendor.import", *TARGET_DELETE, "guardrail.manage"),
        "DELETE /v1/vendors/{origin}/{entity}/{entity_id}",
    ),
    *links(("public.invoke-webhook", "assistant.use", _WORKFLOW_USE), "POST /v1/webhooks/{webhook_id}"),
    *links(
        ("workflow.list",),
        "GET /v1/workflows",
        "GET /v1/workflows/users",
        "GET /v1/workflows/sub-workflow-candidates",
    ),
    *links(("public.read",), "GET /v1/workflows/prebuilt"),
    *links(("template.read",), "GET /v1/workflows/prebuilt/{slug}"),
    *links(
        ("workflow.create",),
        "POST /v1/workflows/prebuilt/{slug}/materialize",
        "POST /v1/workflows",
        "POST /v1/workflows/validate",
    ),
    *links(("workflow.read",), "GET /v1/workflows/id/{workflow_id}"),
    *links(("file.write",), "POST /v1/workflows/icon"),
    *links(("workflow.update", "workflow.share"), "PUT /v1/workflows/{workflow_id}"),
    *links(
        ("workflow.update",),
        "POST /v1/workflows/{workflow_id}/validate",
        "POST /v1/workflows/{workflow_id}/versions/rollback",
        "POST /v1/workflows/{workflow_id}/refine",
    ),
    *links(("workflow.delete",), "DELETE /v1/workflows/{workflow_id}"),
    *links(("generator.use",), "POST /v1/workflows/diagram", "POST /v1/workflows/generate"),
    *links((_WORKFLOW_USE,), "POST /v1/workflows/{workflow_id}/evaluate"),
    *links(
        ("tool.read",),
        "GET /v1/workflows/custom-nodes",
        "GET /v1/workflows/custom-nodes/{custom_node_id}/schema",
    ),
    *links(("workflow.read-history",), "GET /v1/workflows/{workflow_id}/versions"),
    *links(
        (_WORKFLOW_USE,),
        "GET /v1/workflows/recent",
        "POST /v1/workflows/{workflow_id}/executions",
        "DELETE /v1/workflows/{workflow_id}/executions",
    ),
    *links(
        (_WORKFLOW_USE, "workflow.manage-runs"),
        "GET /v1/workflows/{workflow_id}/executions",
        "GET /v1/workflows/{workflow_id}/executions/{execution_id}",
        "DELETE /v1/workflows/{workflow_id}/executions/{execution_id}",
        "PUT /v1/workflows/{workflow_id}/executions/{execution_id}/abort",
        "GET /v1/workflows/{workflow_id}/executions/{execution_id}/export",
        "PUT /v1/workflows/{workflow_id}/executions/{execution_id}/output",
        "PUT /v1/workflows/{workflow_id}/executions/{execution_id}/output/request_changes",
        "PUT /v1/workflows/{workflow_id}/executions/{execution_id}/resume",
        "GET /v1/workflows/{workflow_id}/executions/{execution_id}/states",
        "GET /v1/workflows/{workflow_id}/executions/{execution_id}/states/{state_id}/output",
        "POST /v1/workflows/{workflow_id}/executions/{execution_id}/thoughts",
        "GET /v1/workflows/{workflow_id}/executions/{execution_id}/transitions",
        "GET /v1/workflows/{workflow_id}/executions/{execution_id}/transitions/from/{state_id}",
        "GET /v1/workflows/{workflow_id}/executions/{execution_id}/transitions/to/{state_id}",
    ),
    *links(
        (publish(ObjectType.WORKFLOW),),
        "POST /v1/workflows/{workflow_id}/marketplace/publish",
        "POST /v1/workflows/{workflow_id}/marketplace/publish/validate",
    ),
    *links(("workflow.share",), "POST /v1/workflows/{workflow_id}/marketplace/unpublish"),
)
