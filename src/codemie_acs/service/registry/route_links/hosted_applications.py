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
from codemie_acs.service.registry.route_links.shared import ANALYTICS, links, publish
from codemie_acs.vocabulary import ObjectType

_HOSTED_APPLICATION_UPDATE: Final = "hosted-application.update"

LINKS: Final[tuple[RouteLink, ...]] = (
    *links(("hosted-application.read-capabilities",), "GET /v1/hosted-applications/capabilities"),
    *links(
        ("hosted-application.self-service",),
        "GET /v1/hosted-applications/usage",
        "POST /v1/hosted-applications/sessions/revoke",
    ),
    *links(("hosted-application.list",), "GET /v1/hosted-applications", "GET /v1/hosted-applications/users"),
    *links(("hosted-application.open-invite-link",), "POST /v1/hosted-applications/share-links/open"),
    *links(("hosted-application.create",), "POST /v1/hosted-applications"),
    *links(
        ("hosted-application.read",),
        "GET /v1/hosted-applications/{app_id}",
        "GET /v1/hosted-applications/{app_id}/thumbnail",
        "GET /v1/hosted-applications/{app_id}/shared-with",
    ),
    *links(("hosted-application.use", _HOSTED_APPLICATION_UPDATE), "POST /v1/hosted-applications/{app_id}/launch"),
    *links(
        (_HOSTED_APPLICATION_UPDATE,),
        "PATCH /v1/hosted-applications/{app_id}",
        "PUT /v1/hosted-applications/{app_id}/cover",
        "DELETE /v1/hosted-applications/{app_id}/cover",
        "GET /v1/hosted-applications/{app_id}/original",
        "POST /v1/hosted-applications/{app_id}/select-version",
        "POST /v1/hosted-applications/{app_id}/activate",
        "GET /v1/hosted-applications/{app_id}/versions",
        "POST /v1/hosted-applications/{app_id}/versions",
        "GET /v1/hosted-applications/{app_id}/versions/{version_id}",
        "PUT /v1/hosted-applications/{app_id}/versions/{version_id}/artifact",
        "POST /v1/hosted-applications/{app_id}/versions/{version_id}/reset-upload",
        "POST /v1/hosted-applications/{app_id}/versions/{version_id}/complete",
        "GET /v1/hosted-applications/{app_id}/versions/{version_id}/original",
        "GET /v1/hosted-applications/{app_id}/versions/{version_id}/validation",
        "PUT /v1/hosted-applications/{app_id}/versions/{version_id}/configuration",
        "POST /v1/hosted-applications/{app_id}/versions/{version_id}/cancel",
        "POST /v1/hosted-applications/{app_id}/versions/{version_id}/retry",
    ),
    *links(
        ("hosted-application.share",),
        "GET /v1/hosted-applications/{app_id}/sharable-users",
        "POST /v1/hosted-applications/{app_id}/share",
        "DELETE /v1/hosted-applications/{app_id}/share",
        "GET /v1/hosted-applications/{app_id}/share-link",
        "POST /v1/hosted-applications/{app_id}/share-link",
        "DELETE /v1/hosted-applications/{app_id}/share-link",
        "POST /v1/hosted-applications/{app_id}/marketplace/unpublish",
    ),
    *links((publish(ObjectType.HOSTED_APPLICATION),), "POST /v1/hosted-applications/{app_id}/marketplace/publish"),
    *links(
        ("hosted-application.delete",),
        "DELETE /v1/hosted-applications/{app_id}",
        "GET /v1/hosted-applications/{app_id}/deletion-status",
    ),
    *links(("hosted-application.suspend",), "POST /v1/admin/hosted-applications/{app_id}/security/{action}"),
    *links(ANALYTICS, "GET /v1/analytics/hosted-applications/usage"),
    *links((_HOSTED_APPLICATION_UPDATE, "analytics.read-all"), "GET /v1/analytics/hosted-applications/{app_id}/usage"),
)
