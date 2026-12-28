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

from collections.abc import Callable
from contextlib import nullcontext
from dataclasses import replace
from typing import Any, List, Optional, Type

from codemie_tools.base.file_object import FileObject
from codemie_tools.base.models import Tool, ToolKit, ToolSet
from codemie_tools.file_analysis.email.tools import EmailAnalysisTool
from codemie_tools.file_analysis.models import FileAnalysisConfig
from codemie_tools.file_analysis.toolkit import FileAnalysisToolkit
from codemie_tools.research.toolkit import ResearchConfig, ResearchToolkit
from codemie_tools.vision.toolkit import VisionToolkit
from langchain_core.tools import BaseTool, ToolException

from codemie.agents.tools import CodeToolkit, KBToolkit
from codemie.agents.tools.code.tools_vars import (
    CODE_SEARCH_BY_PATHS_TOOL,
    CODE_SEARCH_TOOL,
    CODE_SEARCH_TOOL_V2,
    READ_FILES_TOOL,
    READ_FILES_WITH_SUMMARY_TOOL,
    REPO_TREE_TOOL,
    REPO_TREE_TOOL_V2,
)
from codemie.agents.tools.ide.ide_toolkit import IdeToolkit
from codemie.agents.tools.kb.search_kb import SEARCH_KB_TOOL
from codemie.agents.tools.platform import PlatformToolkit
from codemie_tools.research.tools_vars import (
    GOOGLE_SEARCH_RESULTS_TOOL,
    TAVILY_SEARCH_TOOL,
    WEB_SCRAPPER_TOOL,
)
from codemie_tools.data_management.code_executor.tools_vars import CODE_EXECUTOR_TOOL
from codemie.configs.research_tool_availability import research_tool_available
from codemie.configs import config
from codemie.configs.code_executor_availability import code_executor_available
from codemie.configs.config import mcp_connect_available
from codemie.clients.elasticsearch import ElasticSearchClient
from codemie.configs.customer_config import customer_config
from codemie.configs.logger import logger
from codemie.core.constants import CodeIndexType, ToolType
from codemie.core.dependecies import get_llm_by_credentials
from codemie.core.exceptions import (
    ModelAvailabilityException,
    ModelNotWhitelistedException,
    NoAllowedModelException,
)
from codemie.core.models import AssistantChatRequest, CodeFields, IdeChatRequest, ToolConfig
from codemie.core.thread import MessageQueue
from codemie.service.file_service.decoded_csv import get_decoded_csv
from codemie.service.file_service.markdown_cache_service import MarkdownCacheService
from codemie.service.file_service.shared_file_text import SharedFileText
from codemie.service.llm.model_availability_service import (
    ModelAvailabilityService,
    ProjectModelPolicy,
    cohort_model_access,
)
from codemie.service.llm.model_check import ModelCheck
from codemie.service.provider.provider_header_context import ProviderHeaderContext
from codemie.core.utils import build_unique_file_objects_list
from codemie.rest_api.models.assistant import (
    Assistant,
    Context,
    ContextType,
    ToolKitDetails,
    VirtualAssistant,
)
from codemie.rest_api.models.conversation import Conversation
from codemie.rest_api.models.index import (
    CodeIndexInfo,
    FilteredIndexInfo,
    IndexInfo,
    KnowledgeBaseIndexInfo,
    ProviderIndexInfo,
)
from codemie.rest_api.security.user import User
from codemie.service.llm_service.llm_service import llm_service
from codemie.service.mcp.auth_warnings import get_mcp_auth_warnings
from codemie.service.mcp.server_instructions import MCPServerInstructions, instructions_for_tools
from codemie.service.tools.agent_tools_result import AgentToolsResult
from codemie.service.tools.context_override import resolve_context_override
from codemie.service.mcp.toolkit_service import MCPToolkitService
from codemie.service.provider import ProviderToolkitsFactory
from codemie.service.script_tool_calls.binding import bind_script_registries
from codemie.service.tools.plugin_tools_delegate import PluginToolsDelegate
from codemie.service.tools.plugin_utils import cleanup_plugin_tool_name
from codemie.service.tools import smart_toolkit_universe
from codemie.service.tools.toolkit_lookup_service import ToolkitLookupService

# NOTE: Kept as a module attribute for backward compatibility with unit tests
# that patch `codemie.service.tools.toolkit_service.SkillRepository`.

from codemie.repository.skill_repository import SkillRepository  # noqa: F401
from codemie.service.tools.toolkit_settings_service import AzureDevOpsIntegrationUnsupported, ToolkitSettingService
from codemie.service.tools.tools_preprocessing import ToolsPreprocessorFactory
from codemie.service.skills.skill_contributions import SkillContributionsResolver
from codemie.agents.tools.skill.skill_tool import (
    create_skill_companion_file_tool_if_needed,
    create_skill_tool_if_needed,
)
from codemie_tools.data_management.workspace.tools_vars import (
    AGENT_WORKSPACE_TOOLKIT,
    GENERATE_WORKSPACE_IMAGE_TOOL_V2,
)

MCP_AUTH_WARNINGS_METADATA_KEY = "mcp_auth_warnings"


class MissingIntegrationTool(BaseTool):
    """Stands in for a tool whose slot is deliberately left without an integration.

    Kept in the tool set so the model still sees the capability and the failure is explainable:
    calling it reports the missing integration instead of the tool quietly not existing.
    """

    name: str
    description: str
    message: str | None = None  # overrides the default missing-integration text

    def _run(self, *args, **kwargs):
        raise ToolException(
            self.message
            or f"No integration is configured for '{self.name}'. Select one in "
            f"\"Your Integration Settings\", or ask the assistant author to enable automatic "
            f"credentials lookup for this tool."
        )


class ToolkitService:
    """Service for managing and collecting tools for assistants.

    This service is responsible for:
    - Collecting tools from various sources (IDE, context, files, MCP, assistants)
    - Managing toolkit methods and provider toolkits
    - Filtering and preprocessing tools
    - Adding context-specific tools (KB, Provider, Code, Git)
    """

    @staticmethod
    def _get_file_objects_from_request(request: AssistantChatRequest | None) -> list[FileObject] | None:
        """
        Extract file objects from request with proper conversation and history context.

        Args:
            request: The assistant chat request, or None

        Returns:
            List of FileObject instances if request has files, None otherwise
        """
        if not request or not request.file_names:
            return None

        conversation_id = request.conversation_id if request else None
        history_index = request.history_index if request else None

        return build_unique_file_objects_list(request.file_names, conversation_id, history_index)

    @staticmethod
    def _build_provider_headers(
        request_headers: dict[str, str] | None,
        conversation_id: str | None,
        assistant_id: str | None,
        llm_model: str | None,
        history_index: int | None = None,
        temperature: float | None = None,
        top_p: float | None = None,
    ) -> dict[str, str]:
        """Delegates to ProviderHeaderContext for header construction."""
        context = ProviderHeaderContext(
            request_headers=request_headers or {},
            conversation_id=conversation_id,
            history_index=history_index,
            assistant_id=assistant_id,
            llm_model=llm_model,
            temperature=temperature,
            top_p=top_p,
        )
        return context.build()

    # NOTE: tool_registry (codemie_tools/base/tool_registry.py) is the future source of static tool facts.
    # FILE_ANALYSIS has no factory entry here because it is built separately (see add_file_tools in get_tools);
    # a registry-toolkits-vs-factories sync test belongs here.
    @classmethod
    def get_toolkit_methods(
        cls,
        request_headers: dict[str, str] | None = None,
        conversation_id: str | None = None,
        model_check: ModelCheck | None = None,
    ):
        """Get mapping of toolkit types to their factory methods.

        model_check: how the agent's model was resolved, for the toolkits built on it; None holds them to the cohort.

        Returns:
            Dictionary mapping ToolSet enum values to lambda functions that create toolkit instances
        """
        return {
            ToolSet.PLUGIN: lambda assistant, user, llm_model, request_uuid, request: cls._get_plugin_tools_delegate(
                assistant, user, request, request_uuid
            ),
            ToolSet.RESEARCH: lambda assistant, user, llm_model, request_uuid, request: ResearchToolkit.get_toolkit(
                configs=ResearchConfig(
                    google_search_api_key=config.GOOGLE_SEARCH_API_KEY,
                    google_search_cde_id=config.GOOGLE_SEARCH_CSE_ID,
                    tavily_search_key=config.TAVILY_API_KEY,
                ).model_dump()
            ).get_tools(),
            ToolSet.PLATFORM_TOOLS: lambda assistant, user, llm_model, request_uuid, request: PlatformToolkit(
                user=user
            ).get_tools(),
            # Decision (AR-1): the file-system toolkit deliberately keeps the assistant's own CODE
            # datasource and ignores request.context_override; following it is a follow-up for the owners.
            ToolSet.FILE_SYSTEM: lambda assistant, user, llm_model, request_uuid, request: (
                ToolkitSettingService.get_file_system_toolkit(
                    assistant,
                    assistant.project,
                    user,
                    llm_model,
                    request_uuid,
                    request.tools_config if request else None,
                    cls._get_file_objects_from_request(request),
                    conversation_id=request.conversation_id if request else None,
                    model_check=model_check,
                )
            ),
            AGENT_WORKSPACE_TOOLKIT: lambda assistant, user, llm_model, request_uuid, request: (
                ToolkitSettingService.get_agent_workspace_toolkit(
                    assistant,
                    assistant.project,
                    user,
                    llm_model,
                    request_uuid,
                    request,
                )
            ),
            **cls.get_provider_toolkits_methods(
                request_headers=request_headers,
                conversation_id=conversation_id,
            ),
        }

    @classmethod
    def _augment_toolkits_with_feature_flags(  # noqa: PLR0913 - explicit tool assembly context
        cls,
        selected_toolkits: list[ToolKit],
        request: AssistantChatRequest,
        assistant: Assistant,
        user: User,
        llm_model: str,
        request_uuid: str,
        smart_tool_selection_enabled: bool = False,
    ) -> list[ToolKit]:
        """
        Augment toolkits based on feature flags in request.

        Dynamically adds Research or FileSystem toolkits if requested via flags
        and not already present. Under Smart ON only the flag tools themselves decide: each missing flag
        tool is added, into the same-name plain lookup toolkit when there is one.

        Args:
            selected_toolkits: Current list of toolkits
            request: The assistant chat request with feature flags
            assistant: The assistant configuration
            user: The user making the request
            llm_model: The LLM model being used
            request_uuid: Unique request identifier
            smart_tool_selection_enabled: Whether the toolkits come from the Smart ON lookup

        Returns:
            Updated list of toolkits with dynamically added ones
        """
        from codemie.configs.customer_config import customer_config
        from codemie_tools.base.models import Tool
        from codemie_tools.data_management.file_system.toolkit import FileSystemToolkit

        if not request:
            return selected_toolkits

        # Make a copy to avoid mutating the original
        toolkits = list(selected_toolkits)

        # Helper to check if toolkit already exists
        def has_toolkit(toolkit_name: str) -> bool:
            return any(tk.toolkit == toolkit_name or str(tk.toolkit) == toolkit_name for tk in toolkits)

        # Helper to check if any tools from a list are already configured
        def has_any_tool(tool_names: list[str]) -> bool:
            configured_tools = {tool.name for tk in toolkits for tool in tk.tools}
            return any(tool_name in configured_tools for tool_name in tool_names)

        # Web Search feature flag
        # Only add if explicitly requested in the API request AND customer config allows it
        enable_web_search = request.enable_web_search is True and customer_config.is_feature_enabled("webSearch")

        # Smart ON adds each missing flag tool (_add_flag_tools skips present ones): one lookup web tool must not
        # block the others. Smart OFF keeps the old rule, where a same-name toolkit or any flag tool blocks.
        if enable_web_search and (
            smart_tool_selection_enabled
            or (not has_toolkit(ToolSet.RESEARCH) and not has_any_tool(config.DYNAMIC_WEB_SEARCH_TOOLS))
        ):
            logger.debug(f"Dynamically adding Research toolkit for assistant '{assistant.name}' based on feature flag")
            cls._add_flag_tools(
                toolkits,
                ToolSet.RESEARCH,
                [
                    Tool.from_metadata(t)
                    for t in (GOOGLE_SEARCH_RESULTS_TOOL, TAVILY_SEARCH_TOOL, WEB_SCRAPPER_TOOL)
                    if research_tool_available(t.name, config, enable_web_search)
                ],
            )

        # Code Interpreter feature flag
        # Only add if explicitly requested in the API request AND customer config allows it
        # AND the Code Executor is enabled by the operator (disabled by default).
        enable_code_interpreter = (
            request.enable_code_interpreter is True
            and code_executor_available(config)
            and FileSystemToolkit.is_code_executor_enabled()
        )

        if enable_code_interpreter and (
            smart_tool_selection_enabled
            or (not has_toolkit(ToolSet.FILE_SYSTEM) and not has_any_tool(config.DYNAMIC_CODE_INTERPRETER_TOOLS))
        ):
            logger.debug(
                f"Dynamically adding FileSystem toolkit (code interpreter) for assistant "
                f"'{assistant.name}' based on feature flag"
            )
            # Add FileSystem toolkit with code interpreter tools
            cls._add_flag_tools(toolkits, ToolSet.FILE_SYSTEM, [Tool.from_metadata(CODE_EXECUTOR_TOOL)])

        return toolkits

    @staticmethod
    def _add_flag_tools(toolkits: list[ToolKit], toolset: str, flag_tools: list[Tool]) -> None:
        """Add the flag tools missing from every toolkit, in place.

        They go into a copy of the first same-name plain `ToolKit`, else into a new entry. Entries that carry
        integration settings (`ToolKitDetails`: author or skill toolkits) are never extended, so flag tools do
        not inherit an integration chosen for other tools.
        """
        same_name = [i for i, tk in enumerate(toolkits) if tk.toolkit == toolset or str(tk.toolkit) == toolset]
        present = {tool.name for tk in toolkits for tool in tk.tools}
        missing = [tool for tool in flag_tools if tool.name not in present]
        if not missing:
            return
        index = next((i for i in same_name if type(toolkits[i]) is ToolKit), None)
        if index is None:
            toolkits.append(ToolKit(toolkit=toolset, tools=missing))
            return
        existing = toolkits[index]
        toolkits[index] = existing.model_copy(update={"tools": [*existing.tools, *missing]})

    @classmethod
    def _append_workspace_image_tool_if_enabled(
        cls,
        tools: list[BaseTool],
        assistant: Assistant,
        request: AssistantChatRequest,
        user: User,
    ) -> list[BaseTool]:
        if not request:
            return tools

        # Tool exposure should be based on assistant capability.
        # The request flag may only explicitly disable image generation for this run.
        assistant_enabled = getattr(assistant, "enable_image_generation", None) is True
        request_override = getattr(request, "enable_image_generation", None)

        # If assistant doesn't support image generation -> never add.
        if not assistant_enabled:
            return tools

        # If request explicitly disables -> don't add (even if assistant supports it).
        if request_override is False:
            return tools

        if any(tool.name == GENERATE_WORKSPACE_IMAGE_TOOL_V2.name for tool in tools):
            return tools

        image_tool = ToolkitSettingService.get_workspace_image_generation_tool(assistant, user, request)
        if image_tool:
            tools.append(image_tool)

        return tools

    @classmethod
    def get_provider_toolkits_methods(
        cls,
        request_headers: dict[str, str] | None = None,
        conversation_id: str | None = None,
    ):
        """Get provider toolkit methods.

        Returns:
            Dictionary mapping provider toolkit names to their factory methods
        """
        provider_toolkits = ProviderToolkitsFactory.get_toolkits()
        toolkit_methods = {}

        for toolkit in provider_toolkits:
            toolkit_name = toolkit.get_tools_ui_info()['toolkit']

            def _make_toolkit_lambda(_tk=toolkit, _request_headers=request_headers):
                return lambda assistant, user, _llm_model, request_uuid, request: [
                    tool(
                        project_id=assistant.project,
                        user=user,
                        request_uuid=request_uuid,
                        invoke_headers=cls._build_provider_headers(
                            request_headers=_request_headers,
                            conversation_id=request.conversation_id if request else conversation_id,
                            assistant_id=assistant.id,
                            llm_model=_llm_model,
                            history_index=request.history_index if request else None,
                            temperature=assistant.temperature,
                            top_p=assistant.top_p,
                        ),
                    )
                    for tool in _tk.get_toolkit().get_tools()
                ]

            toolkit_methods[toolkit_name] = _make_toolkit_lambda()
        return toolkit_methods

    @classmethod
    def _get_plugin_tools_delegate(
        cls,
        assistant: Assistant,
        user: User,
        request: Optional[AssistantChatRequest],
        request_uuid: str | None = None,
    ) -> list[BaseTool]:
        """Delegate plugin tools retrieval to PluginToolsDelegate.

        Args:
            assistant: The assistant to get plugin tools for
            user: The user making the request
            request: The assistant chat request

        Returns:
            List of plugin tools (LangChain BaseTool instances)
        """
        return PluginToolsDelegate.get_plugin_tools(assistant, user, request, request_uuid)

    @classmethod
    def _merge_skill_toolkits(cls, assistant: Assistant) -> list[ToolKitDetails]:
        """Merge assistant toolkits with required toolkits from attached skills.

        Fetches skills referenced by assistant.skill_ids, collects their toolkits,
        and unions them with the assistant's own toolkits. De-duplicates by toolkit name
        so that if a toolkit is already present on the assistant it is not added twice.

        Args:
            assistant: The assistant whose toolset is being assembled

        Returns:
            Merged list of ToolKitDetails with unique toolkit entries
        """
        return cls._add_skill_toolkits(list(assistant.toolkits or []), assistant)

    @classmethod
    def _add_skill_toolkits(cls, toolkits: list[ToolKit], assistant: Assistant) -> list[ToolKit]:
        """Append the toolkits contributed by the assistant's skills whose name is not already in `toolkits`."""
        if not assistant.skill_ids:
            return list(toolkits)

        skills = SkillContributionsResolver.resolve_skills_for_assistant(assistant)

        existing_toolkit_names = {tk.toolkit for tk in toolkits}
        merged = list(toolkits)

        for skill in skills:
            for toolkit in skill.toolkits or []:
                if toolkit.toolkit not in existing_toolkit_names:
                    merged.append(toolkit)
                    existing_toolkit_names.add(toolkit.toolkit)
                    logger.debug(
                        f"Skill '{skill.name}' contributed toolkit '{toolkit.toolkit}' to assistant '{assistant.name}'"
                    )

        return merged

    @classmethod
    def _smart_toolkit_universe(
        cls,
        assistant: Assistant,
        request: AssistantChatRequest,
        on_lookup_truncated: Callable[[], None] | None = None,
    ) -> list[ToolKit]:
        """Smart ON toolkit universe: the relevance-bounded lookup plus skill toolkits, with author settings.

        `on_lookup_truncated` is called when the lookup ceiling cut ranked tools off.

        Manual tool picks are ignored. An empty query, or a lookup that fails or returns nothing usable,
        falls back to the assistant's own toolkits merged with its skill toolkits.
        """
        query = ToolkitLookupService.build_search_query_with_history(request)
        lookup: list[ToolKit] = []
        if query:
            blocked = smart_toolkit_universe.gated_tool_names(request, assistant)
            # The ceiling is applied over the ranked tool order inside the lookup, with gated tools excluded
            # first so they take no slot. The result is filtered again so the gate holds whatever is returned.
            lookup = ToolkitLookupService.get_tools_by_query(
                query=query,
                limit=None,
                max_tools=config.TOOL_SELECTION_MAX_BOUND_TOOLS,
                exclude_tool_names=blocked,
                on_truncated=on_lookup_truncated,
            )
            lookup = smart_toolkit_universe.remove_gated_tools(lookup, blocked)

        if not lookup:
            fallback = cls._merge_skill_toolkits(assistant)
            if not fallback:
                logger.warning(
                    f"SmartToolLookup: Lookup and fallback are both empty, no core toolkits. "
                    f"AssistantId={assistant.id}, HasQuery={bool(query)}"
                )
            return fallback

        logger.info(
            f"SmartToolLookup: Semantic search selected {len(lookup)} toolkits "
            f"with {sum(len(tk.tools) for tk in lookup)} total tools"
        )
        with_settings = smart_toolkit_universe.apply_author_integration_settings(lookup, assistant.toolkits or [])
        return smart_toolkit_universe.add_skill_toolkits(with_settings, assistant)

    @classmethod
    def _merge_skill_mcp_servers(cls, assistant: Assistant) -> list:
        """Merge assistant MCP servers with required MCP servers from attached skills.

        Fetches skills referenced by assistant.skill_ids, collects their mcp_servers,
        and unions them with the assistant's own mcp_servers. De-duplicates by server name
        so that if a server is already present on the assistant it is not added twice.

        Args:
            assistant: The assistant whose MCP server list is being assembled

        Returns:
            Merged list of MCPServerDetails with unique entries
        """
        if not assistant.skill_ids:
            return list(assistant.mcp_servers or [])

        skills = SkillContributionsResolver.resolve_skills_for_assistant(assistant)

        existing_server_names = {s.name for s in (assistant.mcp_servers or [])}
        merged = list(assistant.mcp_servers or [])

        for skill in skills:
            for mcp_server in skill.mcp_servers or []:
                if mcp_server.name not in existing_server_names:
                    merged.append(mcp_server)
                    existing_server_names.add(mcp_server.name)
                    logger.debug(
                        f"Skill '{skill.name}' contributed MCP server '{mcp_server.name}' "
                        f"to assistant '{assistant.name}'"
                    )

        return merged

    @classmethod
    def get_tools(
        cls,  # NOSONAR(S107)
        assistant: Assistant,
        request: AssistantChatRequest,
        user: User,
        llm_model: str,
        request_uuid: str,
        is_react: bool = True,
        thread_generator: MessageQueue = None,
        exclude_extra_context_tools: bool = False,
        file_objects=None,
        mcp_server_args_preprocessor: Optional[callable] = None,
        smart_tool_selection_enabled: Optional[bool] = False,
        request_headers: dict[str, str] | None = None,
        owner_user_id: str | None = None,
        model_check: ModelCheck | None = None,
    ) -> list[BaseTool]:
        """Collect the tools for an assistant. See collect_agent_tools for the arguments."""
        return cls.collect_agent_tools(
            assistant,
            request,
            user,
            llm_model,
            request_uuid,
            is_react=is_react,
            thread_generator=thread_generator,
            exclude_extra_context_tools=exclude_extra_context_tools,
            file_objects=file_objects,
            mcp_server_args_preprocessor=mcp_server_args_preprocessor,
            smart_tool_selection_enabled=smart_tool_selection_enabled,
            request_headers=request_headers,
            owner_user_id=owner_user_id,
            model_check=model_check,
        ).tools

    @classmethod
    def collect_agent_tools(  # noqa: PLR0913 - assembly parameters threaded through the toolkit build chain
        cls,  # NOSONAR(S107)
        assistant: Assistant,
        request: AssistantChatRequest,
        user: User,
        llm_model: str,
        request_uuid: str,
        is_react: bool = True,
        thread_generator: MessageQueue = None,
        exclude_extra_context_tools: bool = False,
        file_objects=None,
        mcp_server_args_preprocessor: Optional[callable] = None,
        smart_tool_selection_enabled: Optional[bool] = False,
        request_headers: dict[str, str] | None = None,
        owner_user_id: str | None = None,
        shared_file_text: SharedFileText | None = None,
        model_check: ModelCheck | None = None,
    ) -> AgentToolsResult:
        """Main method to collect all tools for an assistant, with the MCP instructions for the prompt.

        Per-user OAuth connect gating is NOT done here: tools assemble regardless of connection
        status, and the caller (build_agent / build_agent_for_workflow) applies one aggregate connect
        gate after assembly via oauth_connect_gate, so all unconnected providers are prompted together.

        When smart_tool_selection_enabled=True, manual tool picks are ignored. The toolkit universe is the
        relevance-bounded semantic lookup (request text plus history) plus the assistant's skill toolkits.
        Lookup toolkits and tools whose names match the assistant's own carry the author's integration
        settings. An empty query, or a lookup that fails or returns nothing, falls back to
        `_merge_skill_toolkits(assistant)`.

        Args:
            assistant: The assistant to collect tools for
            request: The assistant chat request (request.text used for semantic search query)
            user: The user making the request
            llm_model: The LLM model being used
            request_uuid: Unique request identifier
            is_react: Whether the agent uses ReAct pattern
            thread_generator: Thread generator for streaming
            exclude_extra_context_tools: Whether to exclude extra context tools
            file_objects: List of file objects to process
            mcp_server_args_preprocessor: Optional function to preprocess MCP server arguments
            smart_tool_selection_enabled: Whether to enable smart tool lookup (defaults to TOOL_SELECTION_ENABLED)
            shared_file_text: Request-scoped holder, so subagent children convert one file once; None converts per call
            model_check: How llm_model was resolved; None means in the assistant's own project

        Returns:
            AgentToolsResult: The assistant's tools, and the instructions of the MCP servers whose tools are kept
        """
        if not file_objects:
            file_objects = []
        model_check = cls._agent_model_check(assistant, llm_model, model_check)

        tools = []
        # Don't pass optional `skill_contributions` positionally so unit tests that assert
        # `_merge_skill_toolkits(assistant)` (without the second arg) keep working.
        lookup_truncated = False

        def mark_lookup_truncated() -> None:
            nonlocal lookup_truncated
            lookup_truncated = True

        if smart_tool_selection_enabled:
            selected_toolkits = cls._smart_toolkit_universe(
                assistant, request, on_lookup_truncated=mark_lookup_truncated
            )
        else:
            selected_toolkits = cls._merge_skill_toolkits(assistant)

        logger.debug(f"Initializing toolkits for assistant `{assistant.name}. Selected toolkits: {selected_toolkits}")

        # Dynamically add toolkits based on feature flags in request
        selected_toolkits = cls._augment_toolkits_with_feature_flags(
            selected_toolkits,
            request,
            assistant,
            user,
            llm_model,
            request_uuid,
            smart_tool_selection_enabled=bool(smart_tool_selection_enabled),
        )

        # Smart ON: only the author's own picks may resolve credentials through the assistant.
        author_tool_keys = (
            smart_toolkit_universe.author_selected_tool_keys(assistant) if smart_tool_selection_enabled else None
        )
        tools.extend(
            cls.get_core_tools(
                assistant_toolkits=selected_toolkits,
                user_id=user.id,
                project_name=assistant.project,
                assistant_id=assistant.id,
                tools_config=request.tools_config if request else None,
                file_objects=file_objects,
                is_admin=user.is_admin,
                llm_model=llm_model,
                request_uuid=request_uuid,
                conversation_id=request.conversation_id if request else None,
                author_tool_keys=author_tool_keys,
                model_check=model_check,
            )
        )
        cls._bind_sharepoint_file_operations(
            tools,
            user,
            request.conversation_id if request else None,
            llm_model,
            request_uuid,
            assistant.project,
            model_check,
        )
        cls._bind_jira_attachment_operations(tools, user, request.conversation_id if request else None)
        tools = cls._append_stored_file_tool_if_needed(tools, user.id, request.conversation_id if request else None)
        logger.debug(f"Initialized core tools for assistant `{assistant.name}`. Total tools: {len(tools)}")

        # Context tools
        tools.extend(
            cls.add_context_tools(
                assistant,
                request,
                llm_model,
                user,
                request_uuid,
                is_react,
                exclude_extra_context_tools,
                request_headers=request_headers,
                smart_tool_selection_enabled=smart_tool_selection_enabled,
                model_check=model_check,
            )
        )
        logger.debug(f"Initialized context tools for assistant `{assistant.name}`. Total tools: {len(tools)}")

        # Skill tool - added only if assistant has attached skills
        skill_tool = create_skill_tool_if_needed(
            assistant_config=assistant,
            user=user,
            conversation_id=request.conversation_id if request else None,
        )
        if skill_tool:
            tools.append(skill_tool)
            logger.debug(f"Initialized skill tool for assistant `{assistant.name}`. Total tools: {len(tools)}")

        skill_file_tool = create_skill_companion_file_tool_if_needed(
            assistant_config=assistant,
            user=user,
        )
        if skill_file_tool:
            tools.append(skill_file_tool)
            logger.debug(f"Initialized skill file tool for assistant `{assistant.name}`. Total tools: {len(tools)}")

        # File tools
        file_analysis_configured = any(tk.toolkit == ToolSet.FILE_ANALYSIS for tk in selected_toolkits)
        if file_objects or file_analysis_configured:
            tools.extend(
                cls.add_file_tools(
                    assistant,
                    file_objects,
                    request_uuid,
                    llm_model=llm_model,
                    shared_file_text=shared_file_text,
                    model_check=model_check,
                )
            )
            logger.debug(f"Initialized file tools for assistant `{assistant.name}`. Total tools: {len(tools)}")

        loaded_tools, mcp_instructions = cls._get_tools(
            assistant=assistant,
            request=request,
            user=user,
            llm_model=llm_model,
            request_uuid=request_uuid,
            thread_generator=thread_generator,
            mcp_server_args_preprocessor=mcp_server_args_preprocessor,
            request_headers=request_headers,
            augmented_toolkits=selected_toolkits,
            owner_user_id=owner_user_id,
            model_check=model_check,
        )
        tools.extend(loaded_tools)
        # The Code Executor belongs to the File System toolkit, which is built with `loaded_tools`, not the core tools.
        cls._bind_code_executor_stored_files(tools, user.id, request.conversation_id if request else None)

        tools = cls._append_workspace_image_tool_if_enabled(tools, assistant, request, user)
        tools = cls._append_request_user_input_tool_if_enabled(tools, assistant, thread_generator, request, is_react)
        # Last step: the list is final, so a workspace script can call exactly these tools.
        bind_script_registries(tools, assistant)
        return AgentToolsResult(
            tools=tools,
            mcp_instructions=instructions_for_tools(mcp_instructions, tools),
            tools_truncated=lookup_truncated,
        )

    @staticmethod
    def _agent_model_check(assistant: Assistant, llm_model: str, model_check: ModelCheck | None) -> ModelCheck:
        """The given check, else the one of an agent running on llm_model in the assistant's own project."""
        return model_check or replace(ModelCheck.for_asset(assistant.project, assistant.is_global), router=llm_model)

    @classmethod
    def _append_request_user_input_tool_if_enabled(
        cls, tools, assistant, thread_generator, request=None, is_react: bool = True
    ):
        """Register the interactive input tool when the assistant enables interactive features.

        Four gates: the assistant's ``interactive_enabled`` switch, a streaming execution
        path, the platform-level ``features:interactiveElements`` customer flag, and the
        client's declared A2UI catalog support (``a2ui_supported_catalogs`` on the chat
        request) — clients that cannot render A2UI (stale tabs, IDE) get no tool and the
        agent asks in plain text.
        """
        declared = getattr(request, "a2ui_supported_catalogs", None) or []
        if (
            getattr(assistant, "interactive_enabled", False)
            and thread_generator is not None
            and customer_config.is_feature_enabled("interactiveElements")
        ):
            from codemie.agents.tools.interactive.request_user_input import RequestUserInputTool
            from codemie.core.a2ui.config import client_supports_catalog

            if client_supports_catalog(declared):
                # `return_direct` routes on the tool name and cannot tell a rejected
                # surface from an accepted one, so on the graph runtime the tool ends the
                # turn itself and a refusal can go back to the model. The classic executor
                # understands no such control flow and keeps the flag.
                tools.append(RequestUserInputTool(thread_generator=thread_generator, return_direct=is_react))
        return tools

    @classmethod
    def get_core_tools(  # noqa: PLR0913 - assembly parameters threaded through the toolkit build chain
        cls,
        assistant_toolkits: List[ToolKit],
        user_id: str,
        project_name: str,
        assistant_id: Optional[str],
        tools_config: Optional[List[ToolConfig]],
        file_objects=None,
        is_admin: bool = False,
        llm_model: Optional[str] = None,
        request_uuid: Optional[str] = None,
        conversation_id: str | None = None,
        author_tool_keys: set[tuple[str, str]] | None = None,
        model_check: ModelCheck | None = None,
    ) -> list[BaseTool]:
        """The configured tools of the toolkits.

        model_check: how llm_model was resolved; None holds the tools to the cohort and the OCR model to project_name.
        """
        tools = []
        for assistant_toolkit in assistant_toolkits:
            logger.debug(f"Processing toolkit: {assistant_toolkit.toolkit}")
            toolkit_tools = cls._initialize_toolkit_tools(
                assistant_toolkit.toolkit,
                assistant_toolkit.tools,
                user_id,
                project_name,
                assistant_id,
                tools_config,
                file_objects,
                is_admin,
                llm_model=llm_model,
                request_uuid=request_uuid,
                toolkit_details=assistant_toolkit,
                conversation_id=conversation_id,
                author_tool_keys=author_tool_keys,
                model_check=model_check,
            )
            tools.extend(toolkit_tools)
        return tools

    @classmethod
    def _initialize_toolkit_tools(  # noqa: PLR0913 - assembly parameters threaded through the toolkit build chain
        cls,  # NOSONAR(S107)
        assistant_toolkit: str,
        assistant_tools: List[Tool],
        user_id: str,
        project_name: str,
        assistant_id: Optional[str],
        tools_config: Optional[List[ToolConfig]],
        file_objects=None,
        is_admin: bool = False,
        llm_model: Optional[str] = None,
        request_uuid: Optional[str] = None,
        toolkit_details=None,
        conversation_id: str | None = None,
        author_tool_keys: set[tuple[str, str]] | None = None,
        model_check: ModelCheck | None = None,
    ) -> list[BaseTool]:
        """Process tools from a single toolkit and initialize them.

        Args:
            assistant_toolkit: The toolkit to process
            user_id: User ID for retrieving stored configurations
            project_name: Project name for configuration lookup
            assistant_id: Assistant ID for configuration lookup
            tools_config: Optional list of tool configurations from request
            toolkit_details: The assistant's toolkit entry, carrying the decisions the author made
                for the whole toolkit (a pinned integration, automatic lookup on or off)
            author_tool_keys: (toolkit, tool) pairs the author selected. When given, any other tool is
                initialized without the assistant, so its credentials come only from the invoking user's
                and project settings and never from the author's pinned integration or user mapping.
                None keeps the assistant for every tool (manual selection).

        Returns:
            List of initialized tool instances from this toolkit
        """
        toolkit_tools = []
        for assistant_tool in assistant_tools:
            # Smart ON: a tool the author did not select is never resolved through the assistant. Same flag
            # EPMCDME-10972 sets for skill-contributed tools, so both paths share one mechanism.
            is_skill_contributed = (
                author_tool_keys is not None and (assistant_toolkit, assistant_tool.name) not in author_tool_keys
            )
            tool = cls._initialize_tool(
                assistant_toolkit,
                assistant_tool,
                user_id,
                project_name,
                assistant_id,
                tools_config,
                file_objects,
                is_admin,
                llm_model=llm_model,
                request_uuid=request_uuid,
                toolkit_details=toolkit_details,
                conversation_id=conversation_id,
                is_skill_contributed=is_skill_contributed,
                model_check=model_check,
            )
            if tool:
                toolkit_tools.append(tool)
        return toolkit_tools

    @classmethod
    def _initialize_tool(  # noqa: PLR0911, PLR0913 - one return per skip reason; assembly parameters of the build chain
        cls,  # NOSONAR(S107)
        assistant_toolkit: str,
        assistant_tool: Tool,
        user_id: str,
        project_name: str,
        assistant_id: Optional[str],
        tools_config: Optional[List[ToolConfig]],
        file_objects=None,
        is_admin: bool = False,
        llm_model: Optional[str] = None,
        request_uuid: Optional[str] = None,
        toolkit_details=None,
        conversation_id: str | None = None,
        is_skill_contributed: bool = False,
        model_check: ModelCheck | None = None,
    ) -> Optional[BaseTool]:
        """Initialize a single tool if its configuration is available.

        This method handles tool initialization with or without configuration
        using ToolMetadataService for consistency with validation.

        Args:
            assistant_toolkit: The toolkit containing the tool
            assistant_tool: The tool metadata to initialize
            user_id: User ID for retrieving stored configurations
            project_name: Project name for configuration lookup
            assistant_id: Assistant ID for configuration lookup
            tools_config: Optional list of tool configurations from request
            file_objects: Optional file objects for FileConfigMixin tools
            is_admin: Whether this is an admin request
            llm_model: Optional LLM model name for tools that support chat_model injection
            request_uuid: Optional request UUID for LLM tracking
            toolkit_details: The assistant's toolkit entry; toolkits that carry one integration for
                all their tools hold the author's decisions there rather than on the tool
            is_skill_contributed: Whether the author did not choose this tool: it came from a skill, or from the
                Smart ON universe without being one of the author's picks. Its credential lookup must never
                resolve to the assistant author's pinned integration, only to the consuming user's own settings.
            model_check: How llm_model was resolved, see get_core_tools

        Returns:
            Initialized tool instance or None if initialization failed
        """
        from codemie.service.tools.tool_metadata_service import ToolMetadataService

        logger.debug(f"Initializing tool for toolkit: {assistant_toolkit}. Tool: {assistant_tool.name}")

        # Get tool and toolkit definitions (single call to avoid duplication)
        tool_definition, toolkit_definition = ToolMetadataService._get_tool_and_toolkit_definitions(
            assistant_tool.name, assistant_toolkit
        )

        if tool_definition is None or toolkit_definition is None:
            return None

        if not tool_definition.tool_class:
            logger.error(f"Cannot initialize tool: '{assistant_tool.name}'. No tool class available: {tool_definition}")
            return None

        # Check if tool requires credentials using already fetched definitions
        tool_requires = getattr(tool_definition, 'settings_config', False)
        toolkit_requires = getattr(toolkit_definition, 'settings_config', False)

        if not (tool_requires or toolkit_requires):
            # Tool can be used without config
            logger.debug(
                f"Initializing tool without config: '{assistant_tool.name}'. ToolClass: {tool_definition.tool_class}"
            )
            return tool_definition.tool_class()

        tool_config = cls._find_tool_config_by_name(tools_config, tool_definition.name)

        reporting_tool = cls._tool_reporting_the_missing_integration(
            assistant_tool, tool_definition, tool_config, toolkit_details
        )
        if reporting_tool is not None:
            return reporting_tool

        # Use SettingsService.get_config directly (similar to ToolConfigResolver but with is_admin support)
        from codemie.service.settings.settings import SettingsService

        # The integration the author pinned on this tool; plain Tool objects and unpinned slots have none.
        pinned_setting = getattr(assistant_tool, "settings", None)

        # Per-user OAuth connect gating is not done here: tools assemble regardless of connection
        # status, and the caller applies one aggregate connect gate after assembly (oauth_connect_gate)
        # so all unconnected providers are surfaced together before streaming starts.
        with SettingsService.require_invoking_user_access() if is_skill_contributed else nullcontext():
            stored_config = SettingsService.get_config(
                user_id=user_id,
                project_name=project_name,
                # A tool the author did not choose must never resolve to the assistant author's pinned
                # integration (EPMCDME-9163, EPMCDME-10972) -- assistant_id=None makes every assistant-scoped
                # settings_handler short-circuit, falling through to the consuming user's own settings,
                # same as an unpinned slot. See _initialize_toolkit_tools.
                integration_id=None if is_skill_contributed or pinned_setting is None else pinned_setting.id,
                assistant_id=None if is_skill_contributed else assistant_id,
                tool_config=tool_config,
                config_class=tool_definition.config_class,
                is_admin=is_admin,
                tool_name=tool_definition.name,
            )

        if not stored_config:
            logger.info(f"Skipping tool: '{assistant_tool.name}'. No config found in database.")
            return None

        cls._inject_runtime_dependencies(stored_config, file_objects)

        return cls._instantiate_tool(
            tool_definition,
            assistant_tool,
            stored_config,
            project_name,
            llm_model,
            request_uuid,
            user_id,
            conversation_id,
            model_check=model_check,
        )

    @classmethod
    def _instantiate_tool(  # noqa: PLR0913 - dependencies passed explicitly by callers
        cls,
        tool_definition: Any,
        assistant_tool: Tool,
        stored_config: Any,
        project_name: str,
        llm_model: str | None,
        request_uuid: str | None,
        user_id: str | None = None,
        conversation_id: str | None = None,
        model_check: ModelCheck | None = None,
    ) -> BaseTool:
        """Build the tool instance from its resolved config, injecting the model dependencies it declares."""
        tool_fields = getattr(tool_definition.tool_class, 'model_fields', None)
        if not isinstance(tool_fields, dict):
            tool_fields = {}
        # The OCR factory is independent of chat_model: workflow-built tools carry no llm_model, and a
        # failed chat_model injection must not drop it. Models are built lazily, only when a name is given.
        extra: dict[str, Any] = {}
        if 'ocr_model_factory' in tool_fields:
            extra['ocr_model_factory'] = lambda name: cls._build_ocr_model(
                name, request_uuid, project_name, user_id, model_check
            )
        extra.update(cls._generated_files_dependency(tool_fields, conversation_id, user_id))

        # Pass chat_model at construction time for tools that declare it.
        # Use a multimodal LLM (needed for image/OCR), falling back to the main model.
        if llm_model and 'chat_model' in tool_fields:
            try:
                effective_llm = llm_model
                effective_check = model_check
                require = None
                multimodal_llms = llm_service.get_multimodal_llms()
                if multimodal_llms:
                    effective_llm = multimodal_llms[0]
                    effective_check = None
                    require = llm_service.is_multimodal
                chat_model_instance = get_llm_by_credentials(
                    llm_model=effective_llm,
                    streaming=False,
                    request_id=request_uuid,
                    require=require,
                    model_check=effective_check,
                )
                logger.debug(f"Injecting chat_model (model={effective_llm}) into '{assistant_tool.name}'")
                return tool_definition.tool_class(config=stored_config, chat_model=chat_model_instance, **extra)
            except Exception as e:
                logger.debug(f"Failed to inject chat_model into '{assistant_tool.name}': {e}")

        return tool_definition.tool_class(config=stored_config, **extra)

    @classmethod
    def _bind_sharepoint_file_operations(  # noqa: PLR0913  # Request-scoped user, workspace, and model context.
        cls,
        tools: list[BaseTool],
        user: User,
        conversation_id: str | None,
        llm_model: str,
        request_uuid: str,
        project_name: str,
        model_check: ModelCheck | None = None,
    ) -> None:
        from codemie.service.sharepoint_workspace_service import save_sharepoint_file
        from codemie_tools.sharepoint.tools import SharePointTool

        def vision_model():
            return cls._build_sharepoint_vision_model(llm_model, request_uuid, project_name, user.id, model_check)

        def save_to_workspace(name: str, content: bytes) -> str:
            return save_sharepoint_file(name, content, user, conversation_id)

        for tool in tools:
            if isinstance(tool, SharePointTool):
                tool.bind_file_operations(user.id, vision_model, save_to_workspace if conversation_id else None)

    @classmethod
    def bind_stored_file_operations(cls, tools: list[BaseTool], user: User, conversation_id: str | None) -> None:
        """Bind the Jira attachment writer and the Code Executor stored-file reader to ``user``'s conversation.

        For tools built outside ``get_tools`` (a dedicated workflow tool step); the binding grants nothing beyond what
        the assistant path grants: the same user and the same conversation workspace, none without a conversation.
        """
        cls._bind_jira_attachment_operations(tools, user, conversation_id)
        cls._bind_code_executor_stored_files(tools, user.id, conversation_id)

    @staticmethod
    def _bind_jira_attachment_operations(tools: list[BaseTool], user: User, conversation_id: str | None) -> None:
        """Give the Jira tool its stored-file writer and configured limits; without a conversation it gets none."""
        from codemie.service.stored_file_service import StoredFileWrite, save_stored_file
        from codemie_tools.core.project_management.jira.tools import GenericJiraIssueTool

        def write(path: str, content: bytes, mime: str) -> str:
            return save_stored_file(
                StoredFileWrite(conversation_id=conversation_id, user=user, path=path, content=content, mime=mime),
                vendor="Jira",
            )

        for tool in tools:
            if isinstance(tool, GenericJiraIssueTool):
                tool.attachment_max_bytes = config.JIRA_ATTACHMENT_MAX_BYTES
                tool.attachment_max_uncompressed_bytes = config.JIRA_ATTACHMENT_MAX_UNCOMPRESSED_BYTES
                tool.bind_attachment_operations(write if conversation_id else None, user.id)

    @staticmethod
    def _bind_code_executor_stored_files(tools: list[BaseTool], user_id: str, conversation_id: str | None) -> None:
        """Give the Code Executor its stored-file reader (`stored_file_paths`); without a conversation it gets none."""
        if not conversation_id:
            return
        from codemie.service.generated_files_reader import WorkspaceGeneratedFiles
        from codemie_tools.data_management.code_executor.code_executor_tool import CodeExecutorTool

        for tool in tools:
            if isinstance(tool, CodeExecutorTool):
                tool.generated_files = WorkspaceGeneratedFiles(conversation_id, user_id)

    @staticmethod
    def _append_stored_file_tool_if_needed(
        tools: list[BaseTool], user_id: str, conversation_id: str | None
    ) -> list[BaseTool]:
        """Add the stored-file analysis tool when a conversation exists and the Jira tool is present.

        Independent of the assistant's File Analysis toolkit, so a Jira assistant never downloads a file nothing
        can read.
        """
        if not conversation_id:
            return tools
        from codemie.service.generated_files_reader import WorkspaceGeneratedFiles
        from codemie_tools.core.project_management.jira.tools import GenericJiraIssueTool
        from codemie_tools.file_analysis.stored_file_tool import StoredFileAnalysisTool

        if not any(isinstance(tool, GenericJiraIssueTool) for tool in tools):
            return tools
        return [
            *tools,
            StoredFileAnalysisTool(
                generated_files=WorkspaceGeneratedFiles(conversation_id, user_id),
                max_uncompressed_bytes=config.JIRA_ATTACHMENT_MAX_UNCOMPRESSED_BYTES,
            ),
        ]

    @classmethod
    def _build_sharepoint_vision_model(
        cls,
        llm_model: str,
        request_uuid: str,
        project_name: str,
        user_id: str,
        model_check: ModelCheck | None = None,
    ):
        from langchain_core.tools import ToolException

        allowed_names = llm_service.get_multimodal_llm_names()
        for name in dict.fromkeys([llm_model, *sorted(allowed_names)]):
            if name not in allowed_names:
                continue
            try:
                return cls._build_ocr_model(name, request_uuid, project_name, user_id, model_check)
            except (ModelNotWhitelistedException, NoAllowedModelException):
                continue
        raise ToolException("No permitted multimodal model is available for SharePoint image analysis.")

    @staticmethod
    def _generated_files_dependency(tool_fields: dict, conversation_id: str | None, user_id: str) -> dict[str, Any]:
        """Generated-file source of the tools that declare it, bound to the request's conversation and user.

        Nothing the model sends can change the binding; a tool built without a conversation gets none.
        """
        if 'generated_files' not in tool_fields or not conversation_id:
            return {}
        from codemie.service.generated_files_reader import WorkspaceGeneratedFiles

        return {'generated_files': WorkspaceGeneratedFiles(conversation_id, user_id)}

    @staticmethod
    def _build_ocr_model(
        name: str,
        request_uuid: Any,
        project_name: str | None = None,
        user_id: str | None = None,
        model_check: ModelCheck | None = None,
    ) -> Any:
        """Build an OCR chat model; the name is LLM-supplied, so it must be an allowed multimodal model.

        Under a cohort limit ModelAccess decides in the project of model_check, or in project_name without one. With
        no limit the user's model override, when one exists, is their whole model set; otherwise the project's
        whitelist applies. It rejects, naming the allowed models, rather than falls back (unlike
        get_llm_by_credentials): a silent swap could land on a model that cannot read images.
        """
        if name not in llm_service.get_multimodal_llm_names():
            raise ValueError("OCR model is not an allowed multimodal model")
        check = model_check or ModelCheck(project_name)
        access = cohort_model_access(user_id, check.project, context="ocr_model")
        if access is not None:
            access.check(name)
        else:
            ToolkitService._ensure_unlimited_user_may_use(name, project_name, user_id)
        return get_llm_by_credentials(llm_model=name, streaming=False, request_id=request_uuid, model_check=check)

    @staticmethod
    def _ensure_unlimited_user_may_use(name: str, project_name: str | None, user_id: str | None) -> None:
        """With no cohort limit: raise when the user's override, else the project's whitelist, excludes the model."""
        override_allows = ModelAvailabilityService.user_override_allows_model(name, user_id, project_name)
        if override_allows is None:
            ToolkitService._ensure_project_allows_model(name, project_name)
        elif not override_allows:
            raise ModelNotWhitelistedException(
                name,
                project_name or "",
                details="Model is not in the user's model override. Please use available models.",
            )

    @staticmethod
    def _ensure_project_allows_model(name: str, project_name: Optional[str]) -> None:
        """Raise ModelNotWhitelistedException when the project's whitelist excludes the model.

        No-op without a project, with the override off, or when the project sets no whitelist. An empty
        whitelist denies every model. A missing project fails closed. Only membership is checked, so a
        whitelist without a default_model does not fail here.
        """
        if not project_name:
            return
        ProjectModelPolicy.for_project(project_name, strict=True, require_default=False).check(name)

    @staticmethod
    def _inject_runtime_dependencies(stored_config: Any, file_objects: Optional[List[FileObject]]) -> None:
        """Attach request-scoped dependencies a tool cannot obtain for itself.

        Both are opt-in per config class, so configs that declare neither mixin are untouched.
        """
        from codemie_tools.base.models import FileConfigMixin

        if isinstance(stored_config, FileConfigMixin) and file_objects:
            stored_config.input_files = file_objects
            logger.debug("Adding input files: %s", len(file_objects))

    @classmethod
    def _tool_reporting_the_missing_integration(
        cls, assistant_tool, tool_definition, tool_config, toolkit_details
    ) -> Optional[BaseTool]:
        """Stand-in tool for a slot deliberately left without credentials, or None when it has some.

        Two deliberate states lead here: the author turned auto lookup off for the slot, or the user
        picked "no integration" explicitly. Both must stay visible and fail on use — dropping the
        tool silently leaves the user guessing why the assistant cannot do what it advertises.
        An integration pinned by the author, on the tool or on the toolkit, always wins and is
        resolved as usual.
        """
        author_pinned = bool(getattr(assistant_tool, 'settings', None)) or bool(
            getattr(toolkit_details, 'settings', None)
        )
        if author_pinned or not cls._integration_deliberately_absent(assistant_tool, tool_config, toolkit_details):
            return None

        logger.info(f"Tool '{assistant_tool.name}' has no integration by choice; it will report that on use.")
        return MissingIntegrationTool(
            name=tool_definition.name,
            description=(
                f"{getattr(tool_definition, 'description', '') or assistant_tool.name} (no integration configured)"
            ),
        )

    @classmethod
    def _integration_deliberately_absent(cls, assistant_tool, tool_config, toolkit_details=None) -> bool:
        """Whether the slot is meant to run without an integration.

        True when the user explicitly chose "no integration" (a stored slot with no id and no inline
        credentials), or when the author disabled automatic credentials lookup and the user has not
        chosen anything. The author can disable it on the tool or, for toolkits that carry one
        integration for all their tools, on the toolkit — either switch governs the slot.
        """
        if tool_config is not None:
            return not tool_config.integration_id and not tool_config.tool_creds

        auto_lookup = getattr(assistant_tool, 'auto_credentials_lookup', True) and getattr(
            toolkit_details, 'auto_credentials_lookup', True
        )
        return not auto_lookup

    @classmethod
    def _find_tool_config_by_name(cls, tools_config: Optional[List[ToolConfig]], name: str) -> Optional[ToolConfig]:
        """Find a specific tool configuration by name from a list of tool configurations.

        Args:
            tools_config: List of tool configurations (may be None)
            name: Name of the tool to find

        Returns:
            The found tool configuration or None if not found
        """
        if tools_config:
            return next((tc for tc in tools_config if tc.name == name), None)
        return None

    @classmethod
    def _process_final_tools_search(
        cls,
        tools: list[BaseTool],
        llm_model: str,
        assistant: Assistant,
        request_uuid: str,
    ) -> list[BaseTool]:
        """Process final tools for semantic search flow.

        Args:
            tools: List of collected tools
            llm_model: The LLM model being used
            assistant: The assistant configuration
            request_uuid: Unique request identifier

        Returns:
            Processed list of tools
        """
        # Deduplicate tools by name
        unique_tools = {tool.name: tool for tool in tools}.values()
        unique_tools_list = list(unique_tools)

        # Apply tool preprocessors based on the LLM model
        preprocessor_chain = ToolsPreprocessorFactory.create_preprocessor_chain(llm_model)
        processed_tools = unique_tools_list
        for preprocessor in preprocessor_chain:
            processed_tools = preprocessor.process(processed_tools)

        # Log tool information
        tool_names = [tool.name for tool in processed_tools]
        logger.info(
            f"ToolSearch: Built agent with {len(processed_tools)} tools: {tool_names}. "
            f"AssistantId={assistant.id}, "
            f"AssistantName={assistant.name}, "
            f"request_uuid={request_uuid}"
        )

        return processed_tools

    @classmethod
    def _determine_mcp_server_lifecycle(cls, request: AssistantChatRequest) -> bool:
        """Determine effective MCP server lifecycle from request or conversation.

        Args:
            request: The assistant chat request

        Returns:
            Boolean indicating whether MCP server should be single-use
        """
        if hasattr(request, 'mcp_server_single_usage') and request.mcp_server_single_usage:
            return request.mcp_server_single_usage

        try:
            conversation = Conversation.get_by_id(request.conversation_id)
            if conversation and hasattr(conversation, 'mcp_server_single_usage'):
                return conversation.mcp_server_single_usage
        except Exception as e:
            logger.warning(f"Failed to determine MCP server lifecycle from conversation: {str(e)}")

        return False

    @classmethod
    def _get_tools(  # noqa: PLR0913 - assembly parameters threaded through the toolkit build chain
        cls,
        assistant: Assistant,
        request: AssistantChatRequest,
        user: User,
        llm_model: str,
        request_uuid: str,
        thread_generator: MessageQueue,
        mcp_server_args_preprocessor: Optional[callable],
        request_headers: dict[str, str] | None = None,
        augmented_toolkits: Optional[list] = None,
        owner_user_id: str | None = None,
        model_check: ModelCheck | None = None,
    ) -> tuple[list[BaseTool], list[MCPServerInstructions]]:
        """Traditional tool collection flow (used when tool search is disabled or fails).

        Args:
            assistant: The assistant to collect tools for
            request: The assistant chat request
            user: The user making the request
            llm_model: The LLM model being used
            request_uuid: Unique request identifier
            thread_generator: Thread generator for streaming
            mcp_server_args_preprocessor: Optional function to preprocess MCP server arguments

        Returns:
            The filtered tools, and the instructions of the MCP servers that contributed them
        """
        tools = []
        mcp_instructions: list[MCPServerInstructions] = []

        # Collect all tools from different sources
        # IDE tools
        if isinstance(request, IdeChatRequest):
            tools.extend(cls.add_ide_tools(request, user))

        # Tools with credentials
        tools.extend(
            cls.add_tools_with_creds(
                assistant,
                user,
                llm_model,
                request_uuid,
                request,
                augmented_toolkits=augmented_toolkits,
                request_headers=request_headers,
                model_check=model_check,
            )
        )

        # MCP tools (includes MCP servers contributed by attached skills)
        if mcp_connect_available(config):
            effective_mcp_server_single_usage = cls._determine_mcp_server_lifecycle(request)
            mcp_result = MCPToolkitService.get_mcp_server_tools_with_instructions(
                cls._merge_skill_mcp_servers(assistant),
                owner_user_id or (user.id if user else None),
                assistant.project,
                request.conversation_id,
                request.tools_config,
                mcp_server_args_preprocessor,
                effective_mcp_server_single_usage,
                assistant_id=assistant.id,
                workflow_execution_id=getattr(request, 'workflow_execution_id', None),
                request_headers=request_headers,
                marketplace_scope=bool(assistant.is_global),
                request_uuid=request_uuid,
            )
            tools.extend(mcp_result.tools)
            mcp_instructions = mcp_result.mcp_instructions
            cls._forward_mcp_auth_warnings_to_request(request)
        elif config.STANDALONE and cls._merge_skill_mcp_servers(assistant):
            logger.warning(
                "MCP Connect is not available in standalone mode; skipping MCP tools for assistant %s",
                assistant.id,
            )
        return cls._process_final_tools_traditional(tools, llm_model, assistant, request_uuid), mcp_instructions

    @classmethod
    def _forward_mcp_auth_warnings_to_request(cls, request: AssistantChatRequest) -> None:
        warnings = get_mcp_auth_warnings(clear=True)
        if not warnings:
            return

        metadata = dict(request.metadata or {})
        metadata[MCP_AUTH_WARNINGS_METADATA_KEY] = warnings
        request.metadata = metadata

    @classmethod
    def _process_final_tools_traditional(
        cls,
        tools: list[BaseTool],
        llm_model: str,
        assistant: Assistant,
        request_uuid: str,
    ) -> list[BaseTool]:
        """Process final tools using traditional logic (no tool search).

        Args:
            tools: List of collected tools
            llm_model: The LLM model being used
            assistant: The assistant configuration
            request_uuid: Unique request identifier

        Returns:
            Processed list of tools
        """
        # Deduplicate tools by name
        unique_tools = {tool.name: tool for tool in tools}.values()
        unique_tools_list = list(unique_tools)

        # Apply tool preprocessors based on the LLM model
        preprocessor_chain = ToolsPreprocessorFactory.create_preprocessor_chain(llm_model)
        processed_tools = unique_tools_list
        for preprocessor in preprocessor_chain:
            processed_tools = preprocessor.process(processed_tools)

        # Log tool information
        cls._log_tool_information(processed_tools, assistant, request_uuid)

        return processed_tools

    @classmethod
    def _log_tool_information(cls, processed_tools: list[BaseTool], assistant: Assistant, request_uuid: str) -> None:
        """Log information about tools being used.

        Args:
            processed_tools: List of processed tools
            assistant: The assistant configuration
            request_uuid: Unique request identifier
        """
        tool_names = [tool.name for tool in processed_tools]
        initial_tool_names = [tool.name for toolkit in assistant.toolkits for tool in toolkit.tools]

        logger.info(
            f"Building agent with initial tools={initial_tool_names}. "
            f"Added tools={tool_names}. "
            f"AssistantId={assistant.id}, "
            f"AssistantName={assistant.name}, "
            f"User={assistant.name if hasattr(assistant, 'name') else 'Unknown'}, "
            f"request_uuid: {request_uuid}. "
        )

    @classmethod
    def add_tools_with_creds(
        cls,
        assistant: Assistant,
        user: User,
        llm_model: str,
        request_uuid: str,
        request: AssistantChatRequest = None,
        skip_filtering: bool = False,
        augmented_toolkits: Optional[list] = None,
        request_headers: dict[str, str] | None = None,
        model_check: ModelCheck | None = None,
    ):
        """Add tools that require credentials from various toolkits.

        Args:
            assistant: The assistant configuration
            user: The user making the request
            llm_model: The LLM model being used
            request_uuid: Unique request identifier
            request: The assistant chat request (optional)
            skip_filtering: If True, return all tools without filtering (for tool search flow)
            augmented_toolkits: Optional augmented toolkits list (includes dynamic tools)
            request_headers: Filtered X-* headers to propagate to provider tool calls
            model_check: How llm_model was resolved; None holds the tools to the cohort

        Returns:
            List of credential-based tools
        """
        tools = []
        # Use augmented toolkits if provided, otherwise use assistant's configured toolkits
        toolkits_to_process = augmented_toolkits if augmented_toolkits is not None else assistant.toolkits
        toolkit_methods = cls.get_toolkit_methods(
            request_headers=request_headers,
            conversation_id=request.conversation_id if request else None,
            model_check=model_check,
        )
        # Smart ON can hold two entries with one toolkit name (author-selected and other lookup tools).
        # filter_tools already unions the tools of every same-name entry, so each toolkit is built once.
        built_toolkits: set[str] = set()
        for toolkit in toolkits_to_process:
            toolkit_name = toolkit.toolkit if isinstance(toolkit.toolkit, ToolSet) else str(toolkit.toolkit)
            if toolkit_name in built_toolkits:
                continue
            built_toolkits.add(toolkit_name)
            toolkit_method = toolkit_methods.get(toolkit_name)
            if toolkit_method:
                all_toolkit_tools = toolkit_method(assistant, user, llm_model, request_uuid, request)
                if skip_filtering:
                    # Tool search flow: add ALL tools without filtering
                    tools.extend(all_toolkit_tools)
                else:
                    # Traditional flow: filter tools based on assistant configuration
                    # Don't include internal tools for Virtual assistants unless explicitly specified
                    include_internal = not isinstance(assistant, VirtualAssistant)
                    tools.extend(
                        cls.filter_tools(
                            toolkits_to_process,
                            toolkit.toolkit,
                            all_toolkit_tools,
                            include_internal,
                        )
                    )
        return tools

    @staticmethod
    def _ensure_context_retrieval_available(context: Context) -> None:
        if context.context_type.is_retrieval_dependent and not ElasticSearchClient.is_configured():
            raise ToolException("Knowledge base / code context is unavailable: retrieval backend is disabled.")

    @staticmethod
    def _resolve_context_override(ids: list[str], user: User) -> list[IndexInfo]:
        return resolve_context_override(ids, user)

    @classmethod
    def _context_entries(
        cls, assistant: Assistant, override_ids: list[str] | None, user: User
    ) -> list[tuple[Context, IndexInfo | None]]:
        """The (context, index row) pairs a turn searches: the request's datasources when it selects some, else the
        assistant's own."""
        if override_ids:
            return [
                (Context(context_type=Context.index_info_type(index), name=index.repo_name), index)
                for index in cls._resolve_context_override(override_ids, user)
            ]
        return [(context, None) for context in assistant.context]

    @classmethod
    def add_context_tools(  # noqa: PLR0913 - explicit request and datasource context
        cls,
        assistant: Assistant,
        request: AssistantChatRequest,
        llm_model: str,
        user: User,
        request_uuid: str,
        is_react: bool = True,
        exclude_extra_context_tools: bool = False,
        request_headers: dict[str, str] | None = None,
        smart_tool_selection_enabled: bool = False,
        model_check: ModelCheck | None = None,
    ):
        """Adds tools based on the context of the assistant.

        Args:
            assistant: The assistant configuration
            request: The assistant chat request
            llm_model: The LLM model being used
            user: The user making the request
            request_uuid: Unique request identifier
            is_react: Whether the agent uses ReAct pattern
            exclude_extra_context_tools: Whether to exclude extra context tools
            request_headers: Filtered X-* headers to propagate to provider tool calls
            model_check: How llm_model was resolved; None holds the tools to the cohort

        Returns:
            List of context-based tools
        """
        tools = []
        # A Code data source on the assistant keeps its Git tools off the per-call path, even when the turn's
        # context override names no Code source (same rule as ToolsService._uses_per_call_git_tools).
        has_code_context = any(c.context_type == ContextType.CODE for c in assistant.context or [])

        # Resolve before building anything so an invalid override leaves no partial tools.
        override_ids = getattr(request, "context_override", None) if request else None
        entries = cls._context_entries(assistant, override_ids, user)
        conversation_id = request.conversation_id if request else None
        history_index = request.history_index if request else None

        for context, index in entries:
            cls._ensure_context_retrieval_available(context)

            if context.context_type == ContextType.KNOWLEDGE_BASE:
                cls._add_kb_tools(tools, context, assistant, llm_model, index=index)
            elif context.context_type == ContextType.PROVIDER:
                cls._add_provider_context_tools(
                    tools,
                    assistant,
                    context,
                    user,
                    request_uuid,
                    index=index,
                    request_headers=request_headers,
                    conversation_id=conversation_id,
                    llm_model=llm_model,
                    history_index=history_index,
                )
            elif context.context_type == ContextType.CODE:
                has_code_context = True
                cls._add_code_tools(
                    tools,
                    context,
                    assistant,
                    request,
                    is_react,
                    exclude_extra_context_tools,
                    index=index,
                    smart_tool_selection_enabled=smart_tool_selection_enabled,
                )

                cls._add_git_related_tools(
                    tools=tools,
                    context=context,
                    assistant=assistant,
                    user_id=user.id,
                    llm_model=llm_model,
                    is_react=is_react,
                    request_uuid=request_uuid,
                    index=index,
                    smart_tool_selection_enabled=bool(smart_tool_selection_enabled),
                    model_check=model_check,
                )

        if not has_code_context:
            cls._add_per_call_git_tools(tools, assistant, user, llm_model, request_uuid, model_check)

        return tools

    @classmethod
    def _add_per_call_git_tools(
        cls,
        tools: list[BaseTool],
        assistant: Assistant,
        user: User,
        llm_model: str,
        request_uuid: str,
        model_check: ModelCheck | None = None,
    ) -> None:
        """Without a Code data source, Git tools come from the Git integration selected on the Git
        toolkit (or its tools); each call names its repository."""
        tools.extend(cls.get_per_call_git_tools(assistant, user.id, llm_model, request_uuid, model_check=model_check))

    @classmethod
    def get_per_call_git_tools(
        cls,
        assistant: Assistant,
        user_id: str,
        llm_model: str,
        request_uuid: str,
        model_check: ModelCheck | None = None,
    ) -> list[BaseTool]:
        """Git tools without a Code data source; each call names its repository.

        Requires one Git integration selected on the Git toolkit (or its tools). With none selected, or
        with tools selecting different integrations, no Git tools are registered — the caller is warned
        instead, the same signal main gave when Git tools had no Git datasource at all.
        """
        from codemie.service.assistant.assistant_integration_validator import AssistantIntegrationValidator

        git_toolkits = [tk for tk in assistant.toolkits if tk.toolkit == ToolSet.GIT and tk.tools]
        if not git_toolkits:
            return []
        selected = AssistantIntegrationValidator.selected_git_integration_ids(git_toolkits)
        if len(selected) > 1:
            logger.warning(
                f"Assistant '{assistant.name}' (id={assistant.id}) has Git tools that select different Git "
                f"integrations; select one Git integration on the Git toolkit."
            )
            return []
        if not selected:
            logger.warning(
                f"Assistant '{assistant.name}' (id={assistant.id}) has Git tools enabled "
                f"but no Git datasource (CODE context) attached. "
                f"Git tools cannot function without a Git datasource — "
                f"attach one in Context & Data Sources."
            )
            return []
        try:
            git_tools = ToolkitSettingService.get_git_tools_for_integration(
                user_id=user_id,
                project_name=assistant.project,
                setting_id=selected.pop(),
                llm_model=llm_model,
                request_uuid=request_uuid,
                assistant_id=assistant.id,
                model_check=model_check,
            )
        except AzureDevOpsIntegrationUnsupported as e:
            # Keep the tools visible and say why they cannot run, instead of dropping them silently.
            return [
                MissingIntegrationTool(
                    name=tool.name,
                    description=f"{tool.description or tool.name} (unavailable: Azure DevOps)",
                    message=str(e),
                )
                for tk in git_toolkits
                for tool in tk.tools
            ]
        # Per-call tools have bare names: match exactly, so update_file does not admit update_file_diff.
        selected_names = {t.name for tk in git_toolkits for t in tk.tools}
        return [t for t in git_tools if t.name in selected_names or t.name.startswith('_')]

    @classmethod
    def add_ide_tools(cls, request: IdeChatRequest, user: User):
        """Add IDE integration tools.

        Args:
            request: The IDE chat request
            user: The user making the request

        Returns:
            List of IDE tools

        Raises:
            ToolException: If IDE settings are invalid
        """
        from codemie.service.settings.settings import SettingsService

        settings = SettingsService.get_ide_settings(user.id, request.ide_installation_id)
        if not settings:
            raise ToolException("Invalid IDE request")

        plugin_key = settings.credential(SettingsService.PLUGIN_KEY)
        prefix = f"{plugin_key}."
        filtered_tools = []
        for tool in request.tools:
            if tool.subject.startswith(prefix):
                filtered_tools.append(tool)

        return IdeToolkit(tool_definitions=filtered_tools, request_id=request.ide_request_id).get_tools()

    @classmethod
    def add_file_tools(
        cls,
        assistant: Assistant,
        file_objects: list[FileObject],
        request_uuid: str,
        llm_model: str | None = None,
        shared_file_text: SharedFileText | None = None,
        model_check: ModelCheck | None = None,
    ):
        """Add file processing tools for images and documents.

        Args:
            assistant: The assistant configuration
            file_objects: List of file objects to process
            request_uuid: Unique request identifier
            llm_model: The model the agent runs on; defaults to the assistant's own model
            shared_file_text: Request-scoped holder of converted text; None converts per call
            model_check: How llm_model was resolved; None holds the file model to the cohort

        Returns:
            List of file analysis tools
        """
        logger.debug(f"Adding file tools for file_objects: {file_objects}")
        llm, multimodal_llm = cls._initialize_llm_for_files(
            assistant, request_uuid, llm_model=llm_model, model_check=model_check
        )

        # Separate files by type
        non_image_files = cls._get_non_image_files(file_objects)
        tools = []

        # Process image files if needed
        if not multimodal_llm and llm:
            tools.extend(cls._process_image_files(file_objects, llm))

        # Process non-image files with FileAnalysisToolkit
        if non_image_files:
            cache_service = MarkdownCacheService()
            # Eagerly warm the cache for all non-image files before the LLM is invoked.
            # On a cache hit this is cheap (one storage read); on a miss we pay the conversion
            # cost upfront so any subsequent tool call for the same file is instant.
            preconverted = cache_service.get_preconverted(non_image_files, shared=shared_file_text)
            decoded_csv = get_decoded_csv(non_image_files, shared=shared_file_text)
            tools.extend(
                FileAnalysisToolkit.get_toolkit(
                    files=non_image_files,
                    chat_model=llm,
                    preconverted_content=preconverted,
                    decoded_content=decoded_csv,
                ).get_tools()
            )

        # EmailAnalysisTool is always included: handles uploaded .eml/.msg files
        # but also accepts `url` and `inline_content` without any uploaded file.
        if not any(getattr(t, "name", "") == "email_analysis_tool" for t in tools):
            tools.append(EmailAnalysisTool(config=FileAnalysisConfig(input_files=[], chat_model=llm)))

        return tools

    @classmethod
    def _initialize_llm_for_files(
        cls,
        assistant: Assistant,
        request_uuid: str,
        llm_model: str | None = None,
        model_check: ModelCheck | None = None,
    ):
        """Initialize LLM for file processing.

        Args:
            assistant: The assistant configuration
            request_uuid: Unique request identifier
            llm_model: The model the agent runs on; defaults to the assistant's own model
            model_check: How llm_model was resolved; a vision model picked here instead is held to the cohort

        Returns:
            Tuple of (llm, is_multimodal_llm)
        """
        llm_deployment_name = llm_service.get_llm_deployment_name(llm_model or assistant.llm_model_type)
        llm = None
        multimodal_llm = True

        multimodal_llms = llm_service.get_multimodal_llms()
        if llm_deployment_name not in multimodal_llms:
            multimodal_llm = False
            if multimodal_llms:
                llm = cls._build_file_vision_model(multimodal_llms[0], request_uuid)
        else:
            llm = get_llm_by_credentials(
                llm_model=llm_deployment_name, streaming=False, request_id=request_uuid, model_check=model_check
            )

        return llm, multimodal_llm

    @staticmethod
    def _build_file_vision_model(name: str, request_uuid: str) -> Any:
        """A model that reads images, or None when the user's limits leave none: files are then read without it."""
        try:
            return get_llm_by_credentials(
                llm_model=name, streaming=False, request_id=request_uuid, require=llm_service.is_multimodal
            )
        except ModelAvailabilityException as e:
            logger.warning(f"No allowed model can read images: {e.message}")
            return None

    @classmethod
    def _get_non_image_files(cls, file_objects: list[FileObject]) -> list:
        """Extract non-image files from file objects.

        Args:
            file_objects: List of file objects to process

        Returns:
            List of non-image file objects
        """
        non_image_files = []
        for file_object in file_objects:
            if not file_object.is_image():
                non_image_files.append(file_object)
        return non_image_files

    @classmethod
    def _process_image_files(cls, file_objects: list[FileObject], llm) -> list:
        """Process image files using Vision toolkit.

        Args:
            file_objects: List of file objects to process
            llm: Language model to use for vision processing

        Returns:
            List of vision tools
        """
        tools = []
        image_files = []

        for file_object in file_objects:
            if file_object.is_image():
                image_files.append(file_object)

        if image_files:
            tools.extend(
                VisionToolkit.get_toolkit(
                    files=image_files,
                    chat_model=llm,
                ).get_tools()
            )

        return tools

    @classmethod
    def filter_tools(
        cls,
        assistant_toolkits: list[ToolKitDetails],
        toolkit_type: str,
        agent_tools: list[Any],
        include_internal_tools=True,
    ):
        """Filters out tools that are not selected in assistant configuration.

        Args:
            assistant_toolkits: List of toolkits configured in the assistant
            toolkit_type: The type of toolkit to filter
            agent_tools: List of available tools from the agent
            include_internal_tools: Whether to include internal tools (starting with '_')

        Returns:
            List of filtered tools
        """
        assistant_tools = []
        for assistant_toolkit in assistant_toolkits:
            if assistant_toolkit.toolkit == toolkit_type:
                assistant_tools.extend(assistant_toolkit.tools)
        assistant_tools_names = [tool.name for tool in assistant_tools]
        filtered_tools = []
        for agent_tool in agent_tools:
            is_plugin_tool = agent_tool.metadata and agent_tool.metadata.get('tool_type') == ToolType.PLUGIN
            has_global_plugin_tool = is_plugin_tool and ToolType.PLUGIN.value.capitalize() in assistant_tools_names

            tool_name = cleanup_plugin_tool_name(agent_tool.name) if is_plugin_tool else agent_tool.name
            tool_enabled = tool_name in assistant_tools_names
            tool_is_internal = tool_name.startswith('_')
            tool_enabled_but_with_suffix = next(
                filter(lambda x, tool_name=tool_name: tool_name.startswith(x + '_'), assistant_tools_names), None
            )

            if (
                tool_enabled
                or has_global_plugin_tool
                or (tool_is_internal and include_internal_tools)
                or tool_enabled_but_with_suffix
            ):
                filtered_tools.append(agent_tool)

        return filtered_tools

    @classmethod
    def _add_kb_tools(
        cls,
        tools: list[BaseTool],
        context: Context,
        assistant: Assistant,
        llm_model: str,
        index: IndexInfo | None = None,
    ):
        """Adds Knowledge Base tools to the list of tools.

        Args:
            tools: List to append KB tools to
            context: The context configuration
            assistant: The assistant configuration
            llm_model: The LLM model being used
            index: Resolved datasource row (context override); skips the project/repo lookup
        """
        kb_index = index or cls._find_index(
            klass=KnowledgeBaseIndexInfo,
            project_name=assistant.project,
            repo_name=context.name,
        )

        if kb_index is None:
            return

        if SEARCH_KB_TOOL.name in (assistant.disabled_context_tools or []):
            return

        tools.extend(KBToolkit.get_tools(kb_index=kb_index, llm_model=llm_model))

    @classmethod
    def _add_provider_context_tools(  # noqa: PLR0913 - tool builder: each parameter is a distinct input to the provider tool
        cls,
        tools: list[BaseTool],
        assistant: Assistant,
        context: Context,
        user: User,
        request_uuid: str,
        request_headers: dict[str, str] | None = None,
        conversation_id: str | None = None,
        llm_model: str | None = None,
        history_index: int | None = None,
        index: IndexInfo | None = None,
    ):
        """Add provider context tools.

        Args:
            tools: List to append provider tools to
            assistant: The assistant configuration
            context: The context configuration
            user: The user making the request
            request_uuid: Unique request identifier for tool instantiation
            request_headers: Filtered X-* headers to propagate to provider tool calls
            conversation_id: Conversation ID for context propagation
            llm_model: LLM model name for context propagation
            history_index: Conversation turn index
            index: Resolved datasource row (context override); skips the lookup and supplies project_id
        """
        index_info = index or cls._find_index(
            klass=ProviderIndexInfo,
            project_name=assistant.project,
            repo_name=context.name,
        )

        if index_info is None:
            return

        provider_id = index_info.provider_fields.provider_id
        provider_toolkits = ProviderToolkitsFactory.get_toolkits_for_provider(provider_id)
        tool_names = [tool.name for toolkit in assistant.toolkits for tool in toolkit.tools]

        invoke_headers = cls._build_provider_headers(
            request_headers=request_headers,
            conversation_id=conversation_id,
            assistant_id=assistant.id,
            llm_model=llm_model,
            history_index=history_index,
            temperature=assistant.temperature,
            top_p=assistant.top_p,
        )

        for toolkit in provider_toolkits:
            context_tools = toolkit().get_datasource_tools(datasource=index_info)

            tools.extend(
                [
                    tool(
                        project_id=index.project_name if index else assistant.project,
                        user=user,
                        request_uuid=request_uuid,
                        datasource=index_info,
                        invoke_headers=invoke_headers,
                    )
                    for tool in context_tools
                    if tool.base_name in tool_names
                ]
            )

    @classmethod
    def _add_code_tools(  # noqa: PLR0913  # Preserve the existing toolkit assembly signature.
        cls,
        tools: list[BaseTool],
        context: Context,
        assistant: Assistant,
        request: AssistantChatRequest,
        is_react: bool = True,
        exclude_extra_context_tools: bool = False,
        index: IndexInfo | None = None,
        smart_tool_selection_enabled: bool = False,
    ):
        """Adds Code tools to the list of tools.

        Args:
            tools: List to append code tools to
            context: The context configuration
            assistant: The assistant configuration
            request: The assistant chat request
            is_react: Whether the agent uses ReAct pattern
            exclude_extra_context_tools: Whether to exclude extra context tools
            index: Resolved datasource row (context override)
        """

        def tool_exists(tool_name: str) -> bool:
            # Smart ON: manual toolkit configuration does not gate code tools.
            if smart_tool_selection_enabled:
                return True
            return any(tool_name == tool.name for toolkit in assistant.toolkits for tool in toolkit.tools)

        code_fields = cls._get_code_fields(assistant, context, index=index)
        repo_tree_with_filtering = tool_exists(REPO_TREE_TOOL_V2.name)
        code_search_with_filtering = tool_exists(CODE_SEARCH_TOOL_V2.name)

        if tool_exists(CODE_SEARCH_BY_PATHS_TOOL.name):
            tools.append(
                CodeToolkit.search_code_by_path_tool(
                    code_fields=code_fields, top_k=request.top_k, is_react=is_react, user_input=request.text
                )
            )
        if tool_exists(READ_FILES_TOOL.name):
            tools.append(
                CodeToolkit.read_files_tool(
                    code_fields=code_fields,
                    is_react=is_react,
                )
            )
        if tool_exists(READ_FILES_WITH_SUMMARY_TOOL.name):
            tools.append(
                CodeToolkit.read_files_with_summary_tool(
                    code_fields=code_fields,
                    is_react=is_react,
                )
            )

        disabled_context_tools = assistant.disabled_context_tools or []
        standard_tree_deselected = REPO_TREE_TOOL.name in disabled_context_tools

        # The V2 ("with filtering") variant is independently selected via toolkits and must stay
        # unaffected by deselecting the standard tool name (AC9 / spec decision D1). Deselection
        # only gates the standard (non-filtered) call.
        def add_default_code_tool(build, tool_name: str, filtered_variant_selected: bool) -> None:
            if filtered_variant_selected:
                tools.append(build(True))
            elif not exclude_extra_context_tools and tool_name not in disabled_context_tools:
                tools.append(build(False))

        add_default_code_tool(
            lambda filtering: CodeToolkit.get_repo_tree_tool(
                code_fields=code_fields,
                is_react=is_react,
                user_input=request.text,
                with_filtering=filtering,
                standard_tree_deselected=standard_tree_deselected,
            ),
            REPO_TREE_TOOL.name,
            repo_tree_with_filtering,
        )
        add_default_code_tool(
            lambda filtering: CodeToolkit.search_code_tool(
                code_fields=code_fields,
                top_k=request.top_k,
                is_react=is_react,
                user_input=request.text,
                with_filtering=filtering,
                standard_tree_deselected=standard_tree_deselected,
            ),
            CODE_SEARCH_TOOL.name,
            code_search_with_filtering,
        )

    @classmethod
    def _add_git_related_tools(  # noqa: PLR0913 - tool builder: each parameter is a distinct input to the git tools
        cls,
        tools: list[BaseTool],
        context: Context,
        assistant: Assistant,
        user_id: str,
        request_uuid: str,
        llm_model: str,
        is_react: bool = True,
        index: IndexInfo | None = None,
        smart_tool_selection_enabled: bool = False,
        model_check: ModelCheck | None = None,
    ):
        """Adds Git tools to the list of tools using repo context.

        Manual selection: Git tools are added when the assistant has the GIT toolkit, filtered to its picks.

        Smart ON: manual picks no longer gate Git tools, so every Git tool is added for a code context. Credentials
        follow the author's picks, as for every other Smart ON tool: the tools the author selected resolve through
        the assistant (its pinned integration), all other Git tools resolve from the invoking user's and project
        settings only, so a shared assistant never lends its author's Git credentials to a tool they did not pick.

        Args:
            tools: List to append Git tools to
            context: The context configuration
            assistant: The assistant configuration
            user_id: The user ID
            request_uuid: Unique request identifier
            llm_model: The LLM model being used
            is_react: Whether the agent uses ReAct pattern
            index: Resolved datasource row (context override); its project is used for credentials
            smart_tool_selection_enabled: Whether manual toolkit selection is ignored
            model_check: How llm_model was resolved; None holds the tools to the cohort
        """
        if context.context_type != ContextType.CODE:
            return

        code_fields = cls._get_code_fields(assistant, context, index=index)
        author_selected_git = ToolSet.GIT in [toolkit.toolkit for toolkit in assistant.toolkits]

        def build_git_tools(assistant_id: str | None) -> list[BaseTool]:
            return ToolkitSettingService.get_git_tools_with_creds(
                code_fields=code_fields,
                project_name=index.project_name if index else assistant.project,
                user_id=user_id,
                llm_model=llm_model,
                assistant_id=assistant_id,
                request_uuid=request_uuid,
                is_react=is_react,
                model_check=model_check,
            )

        if not smart_tool_selection_enabled:
            if author_selected_git:
                tools.extend(cls.filter_tools(assistant.toolkits, ToolSet.GIT, build_git_tools(assistant.id)))
            return

        author_picks = (
            cls.filter_tools(assistant.toolkits, ToolSet.GIT, build_git_tools(assistant.id))
            if author_selected_git
            else []
        )
        picked_names = {tool.name for tool in author_picks}
        tools.extend(author_picks)
        tools.extend(
            tool for tool in cls._build_unpicked_git_tools(build_git_tools, assistant) if tool.name not in picked_names
        )

    @classmethod
    def _build_unpicked_git_tools(
        cls, build_git_tools: Callable[[str | None], list[BaseTool]], assistant: Assistant
    ) -> list[BaseTool]:
        """Build the Git tools the author did not pick, from the invoking user's and project settings only.

        With no Git integration of their own the build fails (e.g. a GitLab token is required). That must not
        block the request, nor drop the author's picks, so those tools are skipped, same as any other tool
        without a resolvable config in `_initialize_tool`.
        """
        from codemie.service.settings.settings import SettingsService

        try:
            with SettingsService.require_invoking_user_access():
                return build_git_tools(None)
        except Exception as e:
            logger.warning(
                f"Skipping unselected Git tools for assistant '{assistant.name}': no usable Git credentials "
                f"for the invoking user or project ({type(e).__name__})"
            )
            return []

    @classmethod
    def _find_code_index(cls, project_name: str, repo_name: str):
        """Find code index by project and repo name.

        Args:
            project_name: The project name
            repo_name: The repository name

        Returns:
            CodeIndexInfo or None if not found
        """
        index_search_result = CodeIndexInfo.filter_by_project_and_repo(project_name=project_name, repo_name=repo_name)

        if len(index_search_result) < 1:
            logger.error(f"Code index not found for project {project_name} and repo {repo_name}")
            return None

        return index_search_result[0]

    @classmethod
    def _get_code_fields(
        cls, assistant: Assistant, context: Context, index: IndexInfo | None = None
    ) -> CodeFields | None:
        """Returns CodeFields object based on the assistant and context.

        Args:
            assistant: The assistant configuration
            context: The context configuration
            index: Resolved datasource row (context override); used instead of the project/repo lookup

        Returns:
            CodeFields object

        Raises:
            ToolException: If code index is not found
        """
        if index is not None:
            try:
                override_index_type = CodeIndexType(index.index_type)
            except ValueError:
                raise ToolException(
                    f"Datasource '{index.repo_name}' has unsupported code index type '{index.index_type}'."
                ) from None
            return CodeFields(
                app_name=index.project_name,
                repo_name=index.repo_name,
                index_type=override_index_type,
                repo_type=index.repo_type,
            )

        code_index = cls._find_code_index(project_name=assistant.project, repo_name=context.name)

        if code_index is None:
            created_by_user_log = f" User: {assistant.created_by.model_dump_json()}. " if assistant.created_by else ""
            logger.error(
                f"Unable to get CodeFields because code index "
                f"is None for project '{assistant.project}' and repo '{context.name}'."
                f"{created_by_user_log}"
            )
            raise ToolException(
                f"Repository: {context.name} is not found. "
                "Please verify data source project name, try to re-index, or delete and re-create the data source. \n"
                f"Project '{assistant.project}'."
            )

        return CodeFields(
            app_name=assistant.project,
            repo_name=context.name,
            index_type=CodeIndexType(code_index.index_type),
            repo_type=code_index.repo_type,
        )

    @classmethod
    def _find_index(cls, klass: Type[FilteredIndexInfo], project_name: str, repo_name: str) -> IndexInfo | None:
        """Finds the index of the given class inherited from IndexInfo by project and repo name.

        Args:
            klass: The IndexInfo subclass to search for
            project_name: The project name
            repo_name: The repository name

        Returns:
            IndexInfo instance or None if not found
        """
        search_result = klass.filter_by_project_and_repo(
            project_name=project_name,
            repo_name=repo_name,
        )

        if len(search_result) < 1:
            logger.error(f"{klass.__name__} datasource index '{repo_name}' not found for project '{project_name}'")
            return None

        return search_result[0]
