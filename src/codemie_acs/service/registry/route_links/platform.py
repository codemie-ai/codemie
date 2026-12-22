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
    *links(("public.sign-in",), "GET /v1/auth/login/{port}"),
    *links(("background-task.read",), "GET /v1/tasks/{id}"),
    *links(("budget.read",), "GET /v1/admin/budgets", "GET /v1/admin/budgets/{budgetId}"),
    *links(
        ("budget.manage",),
        "POST /v1/admin/budgets",
        "POST /v1/admin/budgets/assignments/backfill",
        "POST /v1/admin/budgets/sync",
        "PATCH /v1/admin/budgets/{budgetId}",
        "DELETE /v1/admin/budgets/{budgetId}",
    ),
    *links(("public.index-callback",), "POST /v1/callbacks/index/{index_id}"),
    *links(("public.read",), "GET /v1/assistants/categories"),
    *links(
        ("category.manage",),
        "GET /v1/assistants/categories/list",
        "GET /v1/assistants/categories/{id}",
        "POST /v1/assistants/categories",
        "PUT /v1/assistants/categories/{id}",
        "DELETE /v1/assistants/categories/{id}",
    ),
    *links(
        ("cli-analytics.ingest",),
        "POST /v1/analytics/cli-analytics/event-hooks",
        "POST /v1/analytics/cli-analytics/logs",
        "POST /v1/analytics/cli-analytics/metrics",
        "POST /v1/analytics/cli-analytics/traces",
    ),
    *links(("platform.read-info",), "GET /v1/analytics/cli-analytics/classification-policy"),
    *links(
        ("public.read",),
        "GET /v1/info",
        "GET /v1/healthcheck",
        "GET /v1/healthcheck/ready",
        "GET /v1/healthcheck/model",
    ),
    *links(("platform.read-info",), "GET /v1/deployment-versions"),
)
