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

from dataclasses import dataclass, field

from langchain_core.tools import BaseTool

from codemie.service.mcp.server_instructions import MCPServerInstructions


@dataclass(frozen=True)
class AgentToolsResult:
    """Tools for one agent build, with the MCP instructions that belong to the tools it keeps."""

    tools: list[BaseTool] = field(default_factory=list)
    mcp_instructions: list[MCPServerInstructions] = field(default_factory=list)
    #: The Smart ON lookup ceiling cut ranked tools off before assembly, so the user is owed the generic notice.
    tools_truncated: bool = False
