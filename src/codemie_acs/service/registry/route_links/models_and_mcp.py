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

_ASSISTANT_SHARE: Final = "assistant.share"
_MARKETPLACE_REVIEW: Final = "marketplace.review"

LINKS: Final[tuple[RouteLink, ...]] = (
    *links(("public.resolve-integration",), "POST /v1/internal/integrations/resolve"),
    *links(("public.read",), "GET /v1/categories", "GET /v1/default_models"),
    *links(
        ("llm-model.read",),
        "GET /v1/default_models/{category_id}",
        "GET /v1/llm_models",
        "GET /v1/llm_models/image_generation",
        "GET /v1/embeddings_models",
        "GET /v1/audio_transcription_models",
    ),
    *links(("public.read",), "GET /v1/local-auth/.well-known/jwks.json"),
    *links(
        ("public.sign-in",),
        "POST /v1/local-auth/register",
        "POST /v1/local-auth/verify-email",
        "POST /v1/local-auth/login",
        "POST /v1/local-auth/forgot-password",
        "POST /v1/local-auth/reset-password",
    ),
    *links(("account.manage",), "POST /v1/local-auth/change-password", "POST /v1/local-auth/logout"),
    *links(("log.read",), "POST /v1/logs"),
    *links(
        (_MARKETPLACE_REVIEW,),
        "GET /v1/marketplace-management/entities/{kind}/audit/history",
        "POST /v1/marketplace-management/entities/{kind}/audit/run",
        "GET /v1/marketplace-management/entities/{kind}/audit/status",
        "GET /v1/marketplace-management/entities/{kind}/cleanup",
        "GET /v1/marketplace-management/entities/{kind}/config",
        "PUT /v1/marketplace-management/entities/{kind}/config",
        "GET /v1/marketplace-management/entities/{kind}/facets",
        "GET /v1/marketplace-management/entities/{kind}/marketplace-assistants",
        "GET /v1/marketplace-management/entities/{kind}/overview",
        "GET /v1/marketplace-management/entities/{kind}/pending",
        "POST /v1/marketplace-management/entities/{kind}/pending/{eid}/reject",
        "GET /v1/marketplace-management/entities/{kind}/{eid}",
        "POST /v1/marketplace-management/entities/{kind}/{eid}/assess",
        "GET /v1/marketplace-management/entities/{kind}/{eid}/prompt",
    ),
    *links(
        (_MARKETPLACE_REVIEW, publish(ObjectType.ASSISTANT)),
        "POST /v1/marketplace-management/entities/{kind}/pending/{eid}/approve",
        "POST /v1/marketplace-management/entities/{kind}/pending/{eid}/force-publish",
    ),
    *links(
        (_MARKETPLACE_REVIEW, _ASSISTANT_SHARE),
        "POST /v1/marketplace-management/entities/{kind}/pending/{eid}/withdraw",
        "POST /v1/marketplace-management/entities/{kind}/bulk-unpublish",
    ),
    *links(
        ("mcp-catalog.read", "mcp-catalog.read-connection"),
        "GET /v1/mcp-configs",
        "GET /v1/mcp-configs/{config_id}",
    ),
    *links(
        ("mcp-catalog.manage",),
        "POST /v1/mcp-configs",
        "POST /v1/mcp-configs/{config_id}/clone",
        "PUT /v1/mcp-configs/{config_id}",
        "DELETE /v1/mcp-configs/{config_id}",
    ),
    *links(("mcp-catalog.test", *SETTING_USE), "POST /v1/mcp-configs/{config_id}/test"),
    *links(("mcp-catalog.read",), "GET /v1/mcp/managed-servers"),
    *links(("metric.write",), "POST /v1/metrics"),
    *links(("data-source.share", _ASSISTANT_SHARE), "POST /v1/permissions"),
    *links(
        ("data-source.share", _ASSISTANT_SHARE, "hosted-application.share"),
        "DELETE /v1/permissions/{permission_id}",
    ),
)
