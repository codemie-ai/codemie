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

_DATA_SOURCE_UPDATE: Final = ("data-source.update", "data-source.update.integration", "data-source.share")

LINKS: Final[tuple[RouteLink, ...]] = (
    *links(("project.read",), "GET /v1/application/{app_name}"),
    *links(
        ("data-source.create",),
        "POST /v1/application/{app_name}/index",
        "POST /v1/application/{app_name}/index/svn",
        "POST /v1/index/knowledge_base/confluence",
        "POST /v1/index/knowledge_base/jira",
        "POST /v1/index/knowledge_base/xray",
        "POST /v1/index/knowledge_base/azure_devops_wiki",
        "POST /v1/index/knowledge_base/azure_devops_work_item",
        "POST /v1/index/knowledge_base/file",
        "POST /v1/index/knowledge_base/git_faq",
        "POST /v1/index/knowledge_base/google",
        "POST /v1/index/knowledge_base/sharepoint",
        "POST /v1/index/knowledge_base/xwiki",
        "POST /v1/index/provider",
        "POST /v1/index/health",
        "GET /v1/index/jira/fields",
    ),
    *links(
        _DATA_SOURCE_UPDATE,
        "PUT /v1/application/{app_name}/index/svn/{repo_name}",
        "PUT /v1/application/{app_name}/index/{repo_name}",
        "PUT /v1/index/knowledge_base/confluence",
        "PUT /v1/index/knowledge_base/jira",
        "PUT /v1/index/knowledge_base/xray",
        "PUT /v1/index/knowledge_base/azure_devops_wiki",
        "PUT /v1/index/knowledge_base/azure_devops_work_item",
        "PUT /v1/index/knowledge_base/file",
        "PUT /v1/index/knowledge_base/git_faq",
        "PUT /v1/index/knowledge_base/google",
        "PUT /v1/index/knowledge_base/sharepoint",
        "PUT /v1/index/knowledge_base/xwiki",
        "PUT /v1/index/provider/{index_info_id}",
    ),
    *links(
        ("data-source.update",),
        "PUT /v1/index/knowledge_base/git_faq/reindex",
        "PUT /v1/index/knowledge_base/google/reindex",
        "PUT /v1/index/provider/{index_info_id}/reindex",
    ),
    *links(
        ("data-source.import",),
        "POST /v1/index/provider/datasources/import",
        "GET /v1/index/provider/datasources/import/availability",
    ),
    *links(("data-source.list",), "GET /v1/index", "GET /v1/index/users", "GET /v1/knowledge_bases"),
    *links(
        ("data-source.read",),
        "GET /v1/index/find_id",
        "GET /v1/index/{index_id}",
        "GET /v1/index/{index_id}/export",
        "GET /v1/index/{index_id}/elasticsearch",
        "GET /v1/index/{index_id}/assistants",
    ),
    *links(("data-source.read-app-settings",), "GET /v1/index/{index_id}/settings"),
    *links(("data-source.use",), "POST /v1/index/{datasource_id}/search"),
    *links(("data-source.delete",), "DELETE /v1/index/{index_id}"),
)
