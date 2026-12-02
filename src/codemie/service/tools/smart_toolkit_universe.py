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

"""Smart ON toolkit universe: shaping the semantic lookup result into the toolkits an assistant gets.

`ToolkitService.get_tools` runs the lookup and the fallback; the helpers here gate, cap and annotate the
lookup result. The permission boundary is described in the Smart Tool Selection Permission Boundary
section of `.ai-run/guides/development/security-patterns.md`.
"""

from __future__ import annotations

from typing import Any

from codemie_tools.base.models import Tool, ToolKit

from codemie.configs import config
from codemie.configs.code_executor_availability import code_executor_available
from codemie.configs.customer_config import customer_config
from codemie.configs.logger import logger
from codemie.configs.research_tool_availability import research_tool_available
from codemie.core.models import AssistantChatRequest
from codemie.rest_api.models.assistant import Assistant, ToolDetails, ToolKitDetails
from codemie.service.skills.skill_contributions import SkillContributionsResolver


def gated_tool_names(request: AssistantChatRequest | None, assistant: Assistant) -> set[str]:
    """Names of the lookup tools whose gate is closed for this customer, assistant and request.

    Each gated tool is blocked under the same condition that dynamically adds it on the manual path:
    web search tools (`config.DYNAMIC_WEB_SEARCH_TOOLS`) need the `webSearch` customer flag and the
    request's `enable_web_search`, and each of them must also be usable (`research_tool_available`: in standalone
    the Google and Tavily tools need their API key); the code executor (`config.DYNAMIC_CODE_INTERPRETER_TOOLS`)
    needs the request's `enable_code_interpreter` and `code_executor_available` (the `dynamicCodeInterpreter` flag,
    plus in standalone the operator switch and a cluster connection), and the operator-level code executor setting; the workspace image tool needs the assistant's `enable_image_generation` and a request that does
    not explicitly disable it (`_append_workspace_image_tool_if_enabled`). Tools with no such mapping are never
    gated.
    """
    from codemie_tools.data_management.file_system.toolkit import FileSystemToolkit
    from codemie_tools.data_management.workspace.tools_vars import GENERATE_WORKSPACE_IMAGE_TOOL_V2

    web_search_allowed = (
        request is not None and request.enable_web_search is True and customer_config.is_feature_enabled("webSearch")
    )
    code_interpreter_allowed = (
        request is not None
        and request.enable_code_interpreter is True
        and code_executor_available(config)
        and FileSystemToolkit.is_code_executor_enabled()
    )
    image_generation_allowed = (
        request is not None
        and getattr(assistant, "enable_image_generation", None) is True
        and getattr(request, "enable_image_generation", None) is not False
    )

    blocked: set[str] = set()
    blocked.update(
        name
        for name in config.DYNAMIC_WEB_SEARCH_TOOLS
        if not (web_search_allowed and research_tool_available(name, config, web_search_allowed))
    )
    if not code_interpreter_allowed:
        blocked.update(config.DYNAMIC_CODE_INTERPRETER_TOOLS)
    if not image_generation_allowed:
        blocked.add(GENERATE_WORKSPACE_IMAGE_TOOL_V2.name)
    return blocked


def remove_gated_tools(toolkits: list[ToolKit], blocked: set[str]) -> list[ToolKit]:
    """Drop the `blocked` tools from the lookup result; a toolkit left with no tools is dropped."""
    filtered: list[ToolKit] = []
    for toolkit in toolkits:
        kept = [tool for tool in toolkit.tools if tool.name not in blocked]
        if len(kept) == len(toolkit.tools):
            filtered.append(toolkit)
        elif kept:
            filtered.append(toolkit.model_copy(update={"tools": kept}))
        else:
            logger.debug(f"SmartToolLookup: Dropped toolkit '{toolkit.toolkit}' whose tools are all gated")
    return filtered


def apply_author_integration_settings(lookup: list[ToolKit], assistant_toolkits: list[ToolKitDetails]) -> list[ToolKit]:
    """Carry the author's integration settings onto the lookup tools the author selected.

    A lookup tool matches when the author selected a tool with the same name in the same-name toolkit. Matching
    tools are moved into a `ToolKitDetails` entry that carries the author toolkit's `settings` and
    `auto_credentials_lookup`, and each keeps its own tool-level ones, so it runs against the integration the
    author chose. Lookup tools the author did not select stay in a plain `ToolKit` entry with no author settings
    and resolve credentials from the invoking user's and project defaults only (`author_selected_tool_keys` keeps
    the assistant out of that lookup). A toolkit that mixes both becomes two entries with the same
    toolkit name. Manual tools missing from the lookup are never added back.
    """
    author_toolkits = {tk.toolkit: tk for tk in assistant_toolkits}
    author_tools = {(tk.toolkit, tool.name): tool for tk in assistant_toolkits for tool in tk.tools}

    result: list[ToolKit] = []
    for toolkit in lookup:
        selected = [tool for tool in toolkit.tools if (toolkit.toolkit, tool.name) in author_tools]
        if not selected:
            result.append(toolkit)
            continue
        fields = {field: getattr(toolkit, field) for field in ToolKit.model_fields}
        fields["tools"] = [_tool_details_from(tool, author_tools[(toolkit.toolkit, tool.name)]) for tool in selected]
        fields["label"] = toolkit.label or ""
        fields["settings_config"] = bool(toolkit.settings_config)
        fields.update(_author_integration_fields(author_toolkits.get(toolkit.toolkit)))
        result.append(ToolKitDetails(**fields))

        unselected = [tool for tool in toolkit.tools if (toolkit.toolkit, tool.name) not in author_tools]
        if unselected:
            result.append(toolkit.model_copy(update={"tools": unselected}))
    return result


def author_selected_tool_keys(assistant: Assistant) -> set[tuple[str, str]]:
    """(toolkit, tool) pairs the author selected on the assistant.

    Only these tools may resolve credentials through the assistant (its pinned integrations and per-user
    mapping). Every other tool in the Smart ON universe resolves from the invoking user's and project defaults.
    """
    return {(toolkit.toolkit, tool.name) for toolkit in assistant.toolkits or [] for tool in toolkit.tools}


def add_skill_toolkits(toolkits: list[ToolKit], assistant: Assistant) -> list[ToolKit]:
    """Add the toolkits and tools the assistant's skills require that the universe does not hold yet.

    A skill toolkit whose name is new is appended whole. A skill toolkit whose name is already present
    contributes only its missing tools, as a copy of the skill toolkit holding just those tools. The copy keeps
    the skill toolkit's own details, so skill tools never inherit the settings of a lookup or author entry.
    """
    if not assistant.skill_ids:
        return list(toolkits)

    skills = SkillContributionsResolver.resolve_skills_for_assistant(assistant)

    merged = list(toolkits)
    names = {tk.toolkit for tk in merged}
    present = {(tk.toolkit, tool.name) for tk in merged for tool in tk.tools}
    for skill in skills:
        for toolkit in skill.toolkits or []:
            missing = [tool for tool in toolkit.tools if (toolkit.toolkit, tool.name) not in present]
            if toolkit.toolkit not in names:
                merged.append(toolkit)
            elif missing:
                merged.append(toolkit.model_copy(update={"tools": missing}))
            else:
                continue
            names.add(toolkit.toolkit)
            present.update((toolkit.toolkit, tool.name) for tool in toolkit.tools)
            logger.debug(
                f"Skill '{skill.name}' contributed toolkit '{toolkit.toolkit}' to assistant '{assistant.name}'"
            )
    return merged


def _tool_details_from(tool: Tool, author_tool: ToolDetails | None) -> ToolDetails:
    fields = {field: getattr(tool, field) for field in Tool.model_fields}
    fields["settings_config"] = bool(tool.settings_config)
    fields.update(_author_integration_fields(author_tool))
    return ToolDetails(**fields)


def _author_integration_fields(author_entry: ToolKitDetails | ToolDetails | None) -> dict[str, Any]:
    if author_entry is None:
        return {}
    return {
        "settings": author_entry.settings,
        "auto_credentials_lookup": author_entry.auto_credentials_lookup,
    }
