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

from codemie.core.workflow_models import WorkflowConfig
from codemie.service.mcp.access_control import (
    MCPAccessControlService,
    UnavailableLink,
    build_catalog_map,
    is_link,
)


def _identity(link: UnavailableLink) -> tuple:
    """Stable identity of a link: node kind, node id (or position when it has none) and catalogue entry."""
    address = link.address
    return (address.kind, address.node_id or address.index, link.server.mcp_config_id)


def find_unavailable_mcp_links(workflow: WorkflowConfig, *extra_candidates: WorkflowConfig) -> list[UnavailableLink]:
    """Unavailable catalogue links of a workflow, read over one catalogue lookup (a read failure propagates).

    `workflow` is the candidate parsed from the submitted YAML, so its links resolve to lines. A link found only
    on an extra candidate (e.g. assistants/tools sent directly in the request) keeps its node kind and id but may
    not resolve to a line; one found on both is reported once, keyed by (kind, node id or index, catalogue entry).
    """
    candidates = (workflow, *extra_candidates)
    all_nodes = [MCPAccessControlService.collect_workflow_mcp_nodes(c) for c in candidates]
    links = [server for nodes in all_nodes for _, server in nodes if is_link(server)]
    if not links:
        return []
    catalog_map = build_catalog_map(links)
    result = list(MCPAccessControlService.find_unavailable_links(all_nodes[0], catalog_map))
    seen = {_identity(link) for link in result}
    for nodes in all_nodes[1:]:
        for link in MCPAccessControlService.find_unavailable_links(nodes, catalog_map):
            key = _identity(link)
            if key not in seen:
                seen.add(key)
                result.append(link)
    return result
