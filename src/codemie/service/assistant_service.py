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

import json
from typing import List, Optional, Any
from copy import deepcopy

from elasticsearch import NotFoundError
from langchain_core.callbacks import BaseCallbackHandler
from langchain_core.tools import BaseTool, ToolException
from sqlmodel import Session, and_, select

from codemie.agents.assistant_agent import AIToolsAgent
from codemie.agents.langgraph_agent import LangGraphAgent
from codemie.agents.utils import validate_json_schema
from codemie.configs import config
from codemie.configs.logger import logger
from codemie.configs.customer_config import customer_config
from codemie.core.dependecies import get_disable_prompt_cache, set_disable_prompt_cache
from codemie.core.models import AssistantChatRequest, IdeChatRequest, ToolCallPolicy, ToolConfig
from codemie.core.template_security import render_system_prompt_template, TemplateSecurityError
from codemie.core.thread import MessageQueue
from codemie.core.utils import build_unique_file_objects, build_unique_file_objects_list, append_random_suffix
from codemie.core.workflow_models import WorkflowAssistant, WorkflowState
from codemie.rest_api.models.assistant import (
    Assistant,
    Context,
    ContextType,
    AssistantBase,
    PromptVariable,
    ToolKitDetails,
    get_current_time,
)
from codemie.core.exceptions import ModelNotWhitelistedException, NoAllowedModelException, NoDefaultModelException
from codemie.rest_api.models.conversation import Conversation
from codemie.rest_api.models.index import IndexInfo
from codemie.rest_api.security.user import User
from codemie.rest_api.security.workflow_context import get_current_workflow_id
from codemie.service.assistant import VirtualAssistantService
from codemie.service.assistant.assistant_engine_builder import (
    BuildChannel,
    LangGraphAssistantBuilder,
    ResolvedToolPolicy,
    SubagentBuildContext,
    SubagentHandle,
)
from codemie.service.assistant.agent_build_policy import (
    agent_handle,
    resolve_build_policy,
)
from codemie.service.assistant.assistant_user_mapping_service import assistant_user_mapping_service
from codemie.service.external_agent.kinds import RunPath, ensure_runs, path_for_build
from codemie.service.aws_bedrock.bedrock_orchestration_service import BedrockOrchestratorService
from codemie.service.llm.model_availability_service import (
    ModelAvailabilityService,
    catalog_base_name,
    cohort_model_access,
    is_known_model,
    model_aliases,
    resolve_assistant_model,
)
from codemie.service.headroom.scope import WorkflowHeadroomLayers, resolve_headroom_config
from codemie.service.llm.model_check import ModelCheck
from codemie.service.llm_service.llm_service import llm_service
from codemie.service.mcp.server_instructions import (
    MCPServerInstructions,
    render_instructions_section,
)
from codemie.service.llm_service.utils import set_llm_context
from codemie.service.tools.tools_info_service import ToolsInfoService
from codemie.service.skill_workspace_preparation import prepare_skill_workspace
from codemie.service.tools.toolkit_service import ToolkitService
from codemie.service.skills.skill_contributions import SkillContributionsResolver


class AssistantService:
    json_prompt = """

**IMPORTANT** Your response MUST be a valid JSON document that strictly adheres to the following JSON Schema:
{schema}
**IMPORTANT** DO NOT include any additional text, markdown formatting, or commentary outside of the JSON structure!
**IMPORTANT** If your output does not match the schema, it will be considered invalid!
**IMPORTANT** DO NOT add any additional fields to the JSON, only those defined in the JSON Schema!
**IMPORTANT** DO NOT add any additional text before or after the JSON!
**IMPORTANT** DO NOT return anything other than a JSON document that strictly adheres to the provided JSON Schema!
"""

    suggested_json_prompt = """
Here is the JSON schema/example:
{schema}
Use its fields to optimize tool usage and data gathering as needed. Don't return JSON documents;
Instead, leverage the schema's data to generate deeper insights and improve tool calls.
"""

    _skills_suffix = (
        "\n\n## This assistant has available skills that provide specialized domain/task/purpose knowledge. "
        "Use the `skill` tool to load a required skill by name whenever you need domain-specific guidance, "
        "best practices, or step-by-step instructions for relevant task/ask. "
        "For complex tasks that span multiple/complex tasks/asks, load each relevant skill one by one as needed."
    )

    @classmethod
    def _apply_conversation_runtime_overrides(cls, assistant: Assistant, request: AssistantChatRequest) -> str | None:
        """Apply the conversation's runtime settings to the request and return the user's model pick.

        The pick is request.llm_model, or the conversation's llm_model when the request does not set
        llm_model at all. It is returned, not written onto the request, so a sub-assistant built from
        the same request still reads the conversation model as its own pick.
        """
        if not request or not request.conversation_id:
            return request.llm_model if request else None

        conversation = Conversation.find_by_id(request.conversation_id)
        user_pick = cls._user_model_pick(request, conversation)

        if not conversation:
            return user_pick

        fields_set = request.model_fields_set

        if 'enable_image_generation' not in fields_set and conversation.enable_image_generation is not None:
            request.enable_image_generation = conversation.enable_image_generation

        if 'image_generation_model' not in fields_set and conversation.image_generation_model is not None:
            request.image_generation_model = conversation.image_generation_model

        if request.tool_call_policy is None and conversation.tool_call_policy is not None:
            request.tool_call_policy = ToolCallPolicy(conversation.tool_call_policy)

        # IMPORTANT:
        # Do not mutate the Assistant model in-place with conversation/request overrides.
        # The "enable_image_generation" flag is an assistant capability toggle and must remain
        # controlled by the assistant's own configuration (especially for sub-assistants).
        #
        # Conversation/request overrides should affect *this request execution only* via the request object.
        # (Tool resolution respects the assistant capability and may optionally honor an explicit request disable.)
        return user_pick

    @staticmethod
    def _user_model_pick(request: AssistantChatRequest, conversation: Conversation | None) -> str | None:
        """request.llm_model, or the conversation's model when the request does not set llm_model at all."""
        if 'llm_model' not in request.model_fields_set and conversation and conversation.llm_model:
            return conversation.llm_model
        return request.llm_model

    @classmethod
    def resolve_execution_model(
        cls, assistant: Assistant, request: AssistantChatRequest, user: User | None = None
    ) -> str | None:
        """The model build_agent runs ``assistant`` on for ``request`` (its agent.llm_model), without building it.

        Applies the caller's user-level override first, like build_agent. Silent: build_agent reports a
        substitution, so this pre-build resolution does not log or count it again.
        """
        conversation = Conversation.find_by_id(request.conversation_id) if request.conversation_id else None
        user_pick = cls._user_model_pick(request, conversation)
        return cls._resolve_build_model(assistant, user_pick, user, report=False)

    @staticmethod
    def _resolve_build_model(
        assistant: Assistant,
        user_pick: str | None,
        user: User | None,
        *,
        report: bool,
        model_check: ModelCheck | None = None,
    ) -> str:
        """The user's pick, else the assistant's model, under the user's override, else the project's policy.

        Under a cohort limit ModelAccess decides in the project of model_check, or in the assistant's own without
        one; its substitution is reported whatever report says.
        """
        user_id = getattr(user, "id", None)
        check = model_check or ModelCheck.for_asset(assistant.project, assistant.is_global)
        access = cohort_model_access(user_id, check.project, context="assistant_execution")
        if access is not None:
            return access.choose([user_pick, assistant.llm_model_type], context="assistant_execution")
        user_override_model = ModelAvailabilityService.resolve_user_override_model(
            user_pick or assistant.llm_model_type,
            user_id,
            assistant.project,
            is_global=assistant.is_global,
            report=report,
        )
        return user_override_model or resolve_assistant_model(assistant, user_pick, report_fallback=report)

    @classmethod
    def resolve_requested_model(cls, assistant: Assistant, requested: str, user: User | None = None) -> str | None:
        """The canonical id of ``requested`` when the resolver keeps it as it is, else None.

        Strict, for a caller that refuses where ``resolve_execution_model`` would substitute: None when the model is
        unknown or disabled on the platform, is not allowed to the user or the project, or resolves to another model
        (the project default, the user's default). The canonical id is the catalog's base name."""
        # The resolver falls from a model the override leaves out to the project default, which may be that model.
        if (
            user
            and not assistant.is_global
            and cohort_model_access(user.id, None, context="assistant_execution") is None
            and ModelAvailabilityService.user_override_allows_model(requested, user.id, assistant.project) is False
        ):
            return None
        try:
            resolved = cls._resolve_build_model(assistant, requested, user, report=False)
        except (ModelNotWhitelistedException, NoAllowedModelException, NoDefaultModelException):
            return None
        if not resolved or not is_known_model(requested):
            return None
        if requested not in model_aliases(resolved) and resolved not in model_aliases(requested):
            return None
        return catalog_base_name(resolved)

    @classmethod
    def resolve_default_model(cls, assistant: Assistant, user: User | None = None) -> str | None:
        """The model ``assistant`` runs on when nothing picks one: its own, or its replacement when the user's
        override, the project's list or their cohort doesn't allow it (not an error here)."""
        return cls._resolve_build_model(assistant, None, user, report=False)

    @classmethod
    def get_tools_info(cls, user: User, show_for_ui: bool = False):
        return ToolsInfoService.get_tools_info(show_for_ui=show_for_ui, user=user)

    @staticmethod
    def ensure_unique_slug(slug: str, project: str) -> str:
        """Return a slug unique within the given project.

        Slugs are unique per-project (two assistants in different projects may
        share a slug), so the collision check is scoped to ``project``. When the
        slug is already taken inside that project, a random suffix is appended.
        """
        # No project -> no per-project scope (the partial unique index on
        # (project, slug) doesn't constrain NULL-project rows either), leave as-is.
        if not project:
            return slug
        if Assistant.get_by_fields({"slug.keyword": slug, "project.keyword": project}):
            # Single suffix attempt; the partial unique index is the final backstop
            # should the suffixed slug also collide (astronomically unlikely).
            return append_random_suffix(slug)
        return slug

    @staticmethod
    # System defined built-in variables
    def _get_default_prompt_variables(current_user=""):
        """Get system-defined default prompt variables

        Args:
            current_user: If provided, will override the default empty value for current_user
        """
        return [
            PromptVariable(key="current_user", description="Current username", default_value=current_user),
            PromptVariable(key="date", description="Current date and time", default_value=get_current_time()),
        ]

    @staticmethod
    def render_system_prompt_with_vars(
        system_prompt_template: str,
        prompt_vars: dict[str, str],
        assistant_id: Optional[str] = None,
        user_id: Optional[str] = None,
    ) -> str:
        """Render a system prompt template with provided variables using secure template rendering.

        This method uses sandboxed Jinja2 template rendering to prevent
        Server-Side Template Injection (SSTI) attacks.

        Args:
            system_prompt_template: The Jinja2 template string for the system prompt
            prompt_vars: Dictionary of variable key-value pairs to use in template rendering
            assistant_id: Optional assistant ID (for logging and fetching user-specific variables)
            user_id: Optional user ID (for logging and fetching user-specific variables)

        Returns:
            str: The rendered system prompt

        Raises:
            TemplateSecurityError: If the template contains security violations
        """
        logger.info(
            f"Rendering system prompt template. "
            f"AssistantId={assistant_id or 'N/A'}, "
            f"UserId={user_id or 'N/A'}, "
            f"VariableCount={len(prompt_vars)}"
        )

        # Combine all variables - provided vars + defaults + user-specific overrides
        all_variables = {}

        # First, add default system variables (current_user and date)
        current_user = prompt_vars.get("current_user", "")
        default_vars = AssistantService._get_default_prompt_variables(current_user=current_user)
        logger.debug(f"Default prompt variables: {[var.model_dump() for var in default_vars]}")
        for var in default_vars:
            all_variables[var.key] = var.default_value

        # Then add provided prompt variables (will override defaults if keys overlap)
        all_variables.update(prompt_vars)

        # If assistant_id is provided, fetch user-specific variable overrides
        if assistant_id and user_id:
            try:
                # Lazy import to avoid circular imports
                from codemie.service.assistant.assistant_prompt_variable_mapping_service import (
                    assistant_prompt_variable_mapping_service,
                )

                logger.debug(
                    f"Fetching user-specific variable values for assistant_id={assistant_id}, user_id={user_id}"
                )

                user_variable_values = assistant_prompt_variable_mapping_service.get_user_variable_values(
                    assistant_id, user_id
                )

                if user_variable_values:
                    logger.debug(f"Found user variables (count: {len(user_variable_values)})")
                    all_variables.update(user_variable_values)
                else:
                    logger.debug("No user-specific variable values found")
            except Exception as e:
                logger.warning(
                    f"Failed to fetch user-specific variables for assistant_id={assistant_id}, user_id={user_id}: {e}"
                )

        logger.debug(f"Final template variables for rendering: keys={list(all_variables.keys())}")

        # Use secure template rendering with sandboxing and validation
        try:
            rendered_prompt = render_system_prompt_template(
                template_str=system_prompt_template,
                context=all_variables,
                allow_custom_variables=True,  # Allow custom prompt variables defined by users
            )
            return rendered_prompt

        except TemplateSecurityError as e:
            logger.error(
                f"Security violation detected in system prompt template. "
                f"AssistantId={assistant_id or 'N/A'}, "
                f"UserId={user_id or 'N/A'}, "
                f"Error={str(e)}",
                exc_info=True,
            )
            raise

    @staticmethod
    def get_system_prompt(assistant, user_id, **data):
        """Return prompt with evaluated variables using secure template rendering.

        This method uses sandboxed Jinja2 template rendering to prevent
        Server-Side Template Injection (SSTI) attacks.

        Args:
            assistant: Assistant object to get the prompt from
            user_id: user ID to get personalized variable values
            **data: Override variable values passed at runtime

        Returns:
            str: The rendered system prompt

        Raises:
            TemplateSecurityError: If the template contains security violations
        """
        logger.info(
            f"Generating system prompt for assistant. AssistantId={getattr(assistant, 'id', 'virtual')}, "
            f"UserId={user_id}"
        )

        # Decrypt sensitive default values if present
        if assistant.prompt_variables:
            AssistantService._decrypt_assistant_prompt_variables(assistant)

        # Combine all variables - custom variables from the assistant model + runtime data
        all_variables = {}

        # Add custom variables from the assistant model
        if assistant.prompt_variables:
            sanitized = [
                {
                    **{k: v for k, v in var.model_dump().items() if k != "default_value"},
                    "has_value": bool(var.default_value),
                }
                for var in assistant.prompt_variables
            ]
            logger.debug(f"Assistant prompt variables: {sanitized}")
            for var in assistant.prompt_variables:
                all_variables[var.key] = var.default_value

        # Override with any user-provided data which takes highest precedence
        if data:
            logger.debug(f"Overriding with runtime data: {data}")
            all_variables.update(data)

        # Use the refactored method to render the template
        # This method will handle adding default variables, user-specific variables, and secure rendering
        return AssistantService.render_system_prompt_with_vars(
            system_prompt_template=assistant.system_prompt,
            prompt_vars=all_variables,
            assistant_id=getattr(assistant, 'id', None),
            user_id=user_id,
        )

    @staticmethod
    def _create_subagent_executors(
        assistant: Assistant,
        user: User,
        request: AssistantChatRequest,
        request_uuid: str,
        thread_generator: MessageQueue,
        llm_model: str,
        build_context: SubagentBuildContext,
    ) -> list[SubagentHandle]:
        return LangGraphAssistantBuilder.create_subagent_executors(
            assistant=assistant,
            user=user,
            request=request,
            request_uuid=request_uuid,
            thread_generator=thread_generator,
            llm_model=llm_model,
            build_context=build_context,
        )

    @staticmethod
    def _get_subagent_descriptions(assistant: Assistant, user: User) -> dict[str, str]:
        return LangGraphAssistantBuilder.get_subagent_descriptions_with_contributions(assistant, user)

    @classmethod
    def _build_bedrock_agent(
        cls,
        assistant: Assistant,
        request: AssistantChatRequest,
        user: User,
        request_uuid: str,
        thread_generator: MessageQueue = None,
        tool_callbacks: list[BaseCallbackHandler] = None,
    ) -> AIToolsAgent:
        """Build a Bedrock agent (both Agents and AgentCore Runtime)."""
        logger.info(f"Building Bedrock agent for AssistantId={assistant.id}")
        return AIToolsAgent(
            agent_name=assistant.name,
            description=assistant.description,
            tools=[],  # Bedrock agents don't use tools
            request=request,
            system_prompt=cls.get_system_prompt(assistant, user.id),
            request_uuid=request_uuid,
            user=user,
            is_react=False,  # Bedrock assistants are not reactive
            llm_model="",  # Bedrock assistants don't use standard LLM models
            temperature=assistant.temperature,
            top_p=assistant.top_p,
            thread_generator=thread_generator,
            stream_steps=request.stream,
            callbacks=tool_callbacks or [],
            assistant=assistant,
        )

    @classmethod
    def _apply_marketplace_tool_mappings(
        cls,
        assistant: Assistant,
        user: User,
        request: AssistantChatRequest,
    ) -> None:
        """Apply user-specific tool mappings for shared assistants.

        Every shared assistant — marketplace or project-shared — resolves each unpinned slot
        against the running user's own selection, for regular toolkits as well as MCP servers.
        Private assistants have no other users and stay a no-op.

        Inside a workflow run the executing workflow is bound to the context for the whole run,
        and the user's workflow-scoped selection then overrides their assistant-wide one per slot.
        Reading it from there rather than from a parameter keeps one source of truth with the
        settings-handler chain, which resolves the same scope the same way. Chat binds no workflow
        and keeps reading the assistant scope exactly as before.
        """
        # Global marketplace assistants are handled by the is_global branch in
        # _select_gated_tool_configs, so let them through even in the rare is_global && not-shared
        # case; other non-shared (private) assistants have no other users and stay a no-op.
        if not (assistant.is_global or assistant.shared):
            return

        logger.debug(f"Loading user-specific tool mappings for shared assistant {assistant.id} and user {user.id}")

        if assistant.mcp_servers:
            mcp_server_names = [s.name for s in assistant.mcp_servers]
            logger.debug(f"Assistant has {len(assistant.mcp_servers)} MCP servers: {mcp_server_names}")

        workflow_id = get_current_workflow_id()
        if workflow_id:
            tools_config, _ = assistant_user_mapping_service.get_effective_tools_config(
                assistant_id=assistant.id, user_id=user.id, workflow_id=workflow_id
            )
        else:
            mapping = assistant_user_mapping_service.get_mapping(assistant_id=assistant.id, user_id=user.id)
            tools_config = mapping.tools_config if mapping else []

        if not tools_config:
            logger.debug(f"No tool mappings found for shared assistant {assistant.id} and user {user.id}")
            return

        eligible_configs = cls._select_gated_tool_configs(assistant, tools_config)

        if not eligible_configs:
            logger.debug(f"No gate-eligible tool mappings for assistant {assistant.id} and user {user.id}")
            return

        logger.debug(f"Found {len(eligible_configs)} tool mappings for user {user.id}")
        logger.debug(f"Tool mapping names: {[tc.name for tc in eligible_configs]}")

        local_tools_config = [
            ToolConfig(
                name=tc.name,
                integration_id=tc.integration_id,
            )
            for tc in eligible_configs
        ]

        # Merge with existing tools_config from request
        if request.tools_config:
            logger.debug(
                f"Merging {len(local_tools_config)} mapped tools with {len(request.tools_config)} request tools"
            )
            request.tools_config.extend(local_tools_config)
        else:
            logger.debug(f"Setting {len(local_tools_config)} mapped tools as request tools_config")
            request.tools_config = local_tools_config

    @classmethod
    def _select_gated_tool_configs(cls, assistant: Assistant, tools_config: list) -> list:
        """Select which mapping entries reach the request.

        Every shared assistant — marketplace or project-shared — applies the user's own selection,
        for MCP servers and regular tools alike. Restricting regular tools to marketplace
        assistants here left this path disagreeing with the settings-handler chain, which resolves
        the same mapping regardless of ``is_global``: the same slot could resolve to the user's
        integration through one path and to the author's base config through the other.
        """
        return list(tools_config)

    @classmethod
    def _prepare_system_prompt(
        cls,
        assistant: Assistant,
        user: User,
        request: AssistantChatRequest,
        thread_generator: MessageQueue = None,
        workspace_notices: list[str] | None = None,
        mcp_instructions: list[MCPServerInstructions] | None = None,
    ) -> str:
        """Prepare system prompt with optional IDE decorations, output schema and skill workspace notices."""
        system_prompt = cls.get_system_prompt(assistant, user_id=user.id, current_user=user.username)

        if isinstance(request, IdeChatRequest):
            system_prompt = cls.decorate_system_prompt(system_prompt, request)

        if getattr(assistant, "skill_ids", None):
            system_prompt = f"{system_prompt}{cls._skills_suffix}"

        if request.output_schema:
            schema = json.dumps(request.output_schema)
            output_schema_prompt = cls.suggested_json_prompt.format(schema=schema)
            system_prompt = f"{system_prompt}\n{output_schema_prompt}"

        if (
            getattr(assistant, "interactive_enabled", False)
            and customer_config.is_feature_enabled("interactiveElements")
            # Mirrors _append_request_user_input_tool_if_enabled: only advertise the
            # tool when it is actually registered (streaming path + A2UI-capable client).
            and thread_generator is not None
        ):
            from codemie.core.a2ui.catalog import render_prompt_section
            from codemie.core.a2ui.config import client_supports_catalog

            declared = getattr(request, "a2ui_supported_catalogs", None)
            if client_supports_catalog(declared):
                system_prompt = f"{system_prompt}\n\n{render_prompt_section()}"

        system_prompt = cls._append_mcp_instructions(system_prompt, mcp_instructions, request.conversation_id)

        return cls._append_workspace_notices(system_prompt, workspace_notices)

    @staticmethod
    def _append_mcp_instructions(
        system_prompt: str,
        entries: list[MCPServerInstructions] | None,
        conversation_id: str | None,
    ) -> str:
        """Append the MCP server instructions that reach this build's prompt, if any and if enabled."""
        if not entries or not customer_config.is_feature_enabled("mcpServerInstructions"):
            return system_prompt
        section = render_instructions_section(entries, conversation_id=conversation_id)
        return f"{system_prompt}\n\n{section}" if section else system_prompt

    @staticmethod
    def _append_workspace_notices(system_prompt: str, notices: list[str] | None) -> str:
        """Tell the model which skill files could not be made available in its workspace."""
        if not notices:
            return system_prompt
        joined = "\n".join(f"- {notice}" for notice in notices)
        return f"{system_prompt}\n\n**Workspace setup notices (skill files):**\n{joined}"

    @classmethod
    def _configure_langgraph_agent(
        cls,
        agent_kwargs: dict[str, Any],
        assistant: Assistant,
        user: User,
        request: AssistantChatRequest,
        request_uuid: str,
        thread_generator: MessageQueue,
        llm_model: str,
        smart_tool_selection_enabled: bool,
        resolved_policy: ResolvedToolPolicy,
        build_context: SubagentBuildContext | None = None,
    ) -> bool:
        """Configure LangGraph kwargs; returns ``tree_requires_confirmation``."""
        return LangGraphAssistantBuilder.configure_agent_kwargs(
            agent_kwargs=agent_kwargs,
            assistant=assistant,
            user=user,
            request=request,
            request_uuid=request_uuid,
            thread_generator=thread_generator,
            llm_model=llm_model,
            smart_tool_selection_enabled=smart_tool_selection_enabled,
            resolved_policy=resolved_policy,
            build_context=build_context or SubagentBuildContext(),
            create_subagent_executors=cls._create_subagent_executors,
            get_subagent_descriptions=cls._get_subagent_descriptions,
        )

    @classmethod
    def build_agent(
        cls,
        assistant: Assistant,
        request: AssistantChatRequest,
        user: User,
        request_uuid: str,
        thread_generator: MessageQueue = None,
        tool_callbacks: list[BaseCallbackHandler] = None,
        request_headers: dict[str, str] | None = None,
        is_subagent: bool = False,
        build_context: SubagentBuildContext | None = None,
        channel: BuildChannel | None = None,
    ):
        """Build the agent for ``channel``.

        The channel, together with the request's ``save_history``, decides whether a pause resumes.
        """
        return cls.build_agent_handle(
            assistant=assistant,
            request=request,
            user=user,
            request_uuid=request_uuid,
            thread_generator=thread_generator,
            tool_callbacks=tool_callbacks,
            request_headers=request_headers,
            is_subagent=is_subagent,
            build_context=build_context,
            channel=channel,
        ).agent

    @classmethod
    def build_agent_handle(  # noqa: PLR0913 - dependencies passed explicitly by callers
        cls,
        assistant: Assistant,
        request: AssistantChatRequest,
        user: User,
        request_uuid: str,
        thread_generator: MessageQueue | None = None,
        tool_callbacks: list[BaseCallbackHandler] | None = None,
        request_headers: dict[str, str] | None = None,
        is_subagent: bool = False,
        build_context: SubagentBuildContext | None = None,
        channel: BuildChannel | None = None,
    ) -> SubagentHandle:
        """Build the agent and return it with its resolved policy and tool-confirmation flags.

        The effective tool-call policy is resolved exactly once here, before tool assembly and the
        agent class choice; sub-assistants are built from ``build_context`` (or a root context for ``channel``).
        """
        if (path := path_for_build(channel, is_subagent)) is not None:
            ensure_runs(assistant, path)
        cache_disabled = get_disable_prompt_cache()
        logger.info(
            f"Building agent. Started. "
            f"AssistantId={assistant.id}, "
            f"AssistantName={assistant.name}, "
            f"AssistantType={assistant.type}, "
            f"AssistantContext={assistant.context}, "
            f"AssistantToolkits={len(assistant.toolkits)}, "
            f"User={user.name}, "
            f"request_uuid: {request_uuid}, "
            f"request_model={request.llm_model}, "
            f"assistant_model={assistant.llm_model_type}, "
            f"cache_disabled={cache_disabled}"
        )
        # Because we do inplace changes in following lines, do a copy to keep external object safe
        received_request = request
        request = deepcopy(request)

        user_pick = cls._apply_conversation_runtime_overrides(assistant, request)

        # Resolve the effective tool-call policy once for this assistant (any LangGraph agent may pause).
        resolved_policy, build_context = resolve_build_policy(assistant, request, build_context, channel)

        file_objects = build_unique_file_objects(
            file_names=request.file_names, conversation_id=request.conversation_id, history_index=request.history_index
        )
        request.file_names = list(file_objects.keys())

        # Handle Bedrock assistants (both Agents and AgentCore Runtime) - early return
        if BedrockOrchestratorService.is_bedrock_assistant(assistant):
            set_llm_context(assistant, None, user)
            bedrock_agent = cls._build_bedrock_agent(
                assistant, request, user, request_uuid, thread_generator, tool_callbacks
            )
            return agent_handle(bedrock_agent, tree_requires_confirmation=False, assistant=assistant)

        if dropped := cls.drop_missing_context(assistant):
            logger.warning(
                f"Skipping deleted datasource(s) for assistant. AssistantId={assistant.id}, "
                f"Project={assistant.project}, Datasources={[ctx.name for ctx in dropped]}"
            )

        # Resolve the model once under the project policy, before any agent/subagent initialization.
        # The result is passed explicitly; neither the assistant nor the request is changed.
        # A builtin clone runs on the parent's resolved model, whose substitution the parent already reported.
        # Read via the safe helper: a DB-loaded assistant has no Pydantic private storage, so getattr raises.
        # path. Saved selections and explicit API overrides are validated at their entry points.
        # Calling the guard unconditionally during inference would break existing conversations
        # whose model was deprecated after the conversation was created.
        is_builtin_clone = LangGraphAssistantBuilder._safe_get_runtime_attr(assistant, "_runtime_builtin_subagent")
        model_check = build_context.model_check or ModelCheck.for_asset(assistant.project, assistant.is_global)
        llm_model = cls._resolve_build_model(
            assistant, user_pick, user, report=is_builtin_clone is None, model_check=model_check
        )
        llm_model = llm_service.resolve_disabled_model(llm_model, assistant.project, is_global=assistant.is_global)
        # The LiteLLM budget scope is decided for the model the agent actually runs on: a conversation override can
        # move it to another budget category than the saved model, and models built below fix their billing headers.
        set_llm_context(assistant, None, user, llm_model)

        is_react = llm_model in llm_service.get_react_llms()

        # Select agent class based on configuration
        agent_class = LangGraphAgent if config.ENABLE_LANGGRAPH_AITOOLS_AGENT and not is_react else AIToolsAgent

        # Determine if smart tools should be enabled (BOTH global flag AND assistant setting)
        smart_tool_selection_enabled = config.TOOL_SELECTION_ENABLED and assistant.smart_tool_selection_enabled

        # Apply marketplace tool mappings if needed
        cls._apply_marketplace_tool_mappings(assistant, user, request)

        # Resolve skill contributions once (toolkits/mcp/builtins) to avoid multiple DB calls.
        skill_contributions = SkillContributionsResolver.resolve_for_assistant(assistant)
        # Store on assistant as runtime-only property so downstream consumers can read it
        # without threading through params.
        assistant._runtime_skill_contributions = skill_contributions

        # Make the assistant's skill files available in the workspace before the tools are built; the notices
        # about files that could not be made available reach the model through the system prompt below.
        workspace_notices = prepare_skill_workspace(assistant, request, user)

        agent_model_check = ModelCheck(model_check.project, router=llm_model)

        # Get tools for the agent. Don't gate per-user OAuth connections per-tool during assembly;
        # the aggregate gate below prompts for all unconnected providers together (MCP-style).
        agent_tools = ToolkitService.collect_agent_tools(
            assistant,
            request,
            user,
            llm_model,
            request_uuid,
            is_react,
            thread_generator,
            file_objects=list(file_objects.values()),
            smart_tool_selection_enabled=smart_tool_selection_enabled,
            request_headers=request_headers,
            shared_file_text=build_context.shared_file_text if build_context else None,
            model_check=agent_model_check,
        )
        tools = agent_tools.tools

        # Pre-stream connect gate: if any shared per-user OAuth integration the assistant uses is not
        # connected by the acting user, raise one aggregate gate now (before streaming starts — the
        # only point a connect gate can surface to the UI).
        from codemie.service.tools.oauth_connect_gate import enforce_oauth_connected

        enforce_oauth_connected(tools, user.id)

        # Prepare system prompt with decorations and schema
        system_prompt = cls._prepare_system_prompt(
            assistant, user, request, thread_generator, workspace_notices, mcp_instructions=agent_tools.mcp_instructions
        )

        # Build common agent initialization parameters
        agent_kwargs = {
            "agent_name": assistant.name,
            "description": assistant.description,
            "tools": tools,
            "request": request,
            "system_prompt": system_prompt,
            "request_uuid": request_uuid,
            "user": user,
            "is_react": is_react,
            "llm_model": llm_model,
            "output_schema": request.output_schema,
            "temperature": assistant.temperature,
            "effort": assistant.effort,
            "top_p": assistant.top_p,
            "thread_generator": thread_generator,
            "stream_steps": request.stream,
            "callbacks": tool_callbacks or [],
            "assistant": assistant,
            "model_check": agent_model_check,
        }

        # Configure LangGraph-specific parameters if needed
        tree_requires_confirmation = False
        if agent_class == LangGraphAgent:
            tree_requires_confirmation = cls._configure_langgraph_agent(
                agent_kwargs,
                assistant,
                user,
                request,
                request_uuid,
                thread_generator,
                llm_model,
                smart_tool_selection_enabled,
                resolved_policy=resolved_policy,
                build_context=build_context,
            )
            agent_kwargs["is_subagent"] = is_subagent
            agent_kwargs["tools_dropped_at_lookup"] = agent_tools.tools_truncated
            if not is_subagent:
                agent_kwargs["received_request"] = received_request
            if (headroom_config := resolve_headroom_config(assistant)) is not None:
                agent_kwargs["headroom_config"] = headroom_config

        agent = agent_class(**agent_kwargs)
        logger.info(
            f"Building agent. Finished. "
            f"AssistantId={assistant.id}, "
            f"AssistantName={assistant.name}, "
            f"AssistantContext={assistant.context}, "
            f"UserId={user.id}, "
            f"request_uuid: {request_uuid}. "
            f"Result=["
            f"agent_name={agent.agent_name},"
            f"llm_model={agent.llm_model},"
            f"temperature={agent.temperature},"
            f"top_p={agent.top_p},"
            f"recursion_limit={agent.recursion_limit}]"
        )
        return agent_handle(agent, tree_requires_confirmation, assistant=assistant)

    @classmethod
    def decorate_system_prompt(cls, prompt: str, request: IdeChatRequest):
        return '\n---\n'.join(filter(lambda part: part, [request.prompt_header, prompt, request.prompt_footer])).strip()

    @classmethod
    def propagate_token_limit(
        cls,
        assistant: AssistantBase,
        tools: list[BaseTool],
        token_limit: int,
        source: str = "tool default",
    ):
        for tool in tools:
            if hasattr(tool, 'tokens_size_limit'):
                tool.tokens_size_limit = token_limit
                if hasattr(tool, 'tokens_size_limit_source'):
                    tool.tokens_size_limit_source = source
                logger.debug(
                    f"Setting tokens limit for tool. "
                    f"Assistant={assistant.name}. "
                    f"Tool={tool.name}. "
                    f"Limit={tool.tokens_size_limit}."
                )

    @classmethod
    def prepare_tools_config_from_toolkits(cls, toolkits: List[ToolKitDetails]) -> Optional[List[ToolConfig]]:
        if not toolkits:
            return None

        tools_config = []
        for toolkit in toolkits:
            tools_config.extend(toolkit.get_tool_configs())

        return tools_config if tools_config else None

    @staticmethod
    def load_and_validate_schema(schema: str) -> dict | None:
        try:
            schema: dict = json.loads(schema)
            is_valid_json_schema = validate_json_schema(schema)
            output_schema = schema if is_valid_json_schema else None
            return output_schema
        except json.JSONDecodeError:
            pass

    @classmethod
    def _load_and_configure_workflow_assistant(
        cls,
        workflow_assistant: WorkflowAssistant,
        user: User,
        project_name: str,
        execution_id: str,
        owner_user_id: str | None = None,
    ) -> Assistant:
        """Load assistant (database or virtual) and configure for workflow execution."""
        try:
            if workflow_assistant.assistant_id:
                assistant = Assistant.get_by_id(workflow_assistant.assistant_id)
                # Ensure version is set for database assistants
                if not hasattr(assistant, "version") or assistant.version is None:
                    assistant.version = assistant.version_count if hasattr(assistant, "version_count") else 1
            else:
                assistant = VirtualAssistantService.create_from_virtual_asst_config(
                    user=user,
                    config=workflow_assistant,
                    project_name=project_name,
                    execution_id=execution_id,
                    owner_user_id=owner_user_id,
                )
                # Virtual assistants already have version set to 1 in VirtualAssistantService.create()
        except (KeyError, NotFoundError):
            raise ValueError(f"Assistant wasn't found in database. AssistantId: {workflow_assistant.assistant_id}")

        # Apply workflow-specific overrides
        # assert_model_selectable is NOT called here — validation already runs at workflow
        # create/update time via _assert_assistant_model_selections_selectable. Calling it during execution
        # would break workflows whose model was deprecated after the workflow was saved.
        if workflow_assistant.model:
            assistant.llm_model_type = workflow_assistant.model

        if workflow_assistant.temperature is not None:
            assistant.temperature = workflow_assistant.temperature

        if workflow_assistant.effort is not None:
            assistant.effort = workflow_assistant.effort

        if not assistant.llm_model_type:
            assistant.llm_model_type = llm_service.default_llm_model

        return assistant

    @classmethod
    def _prepare_workflow_system_prompt(
        cls,
        workflow_assistant: WorkflowAssistant,
        assistant: Assistant,
        user: User,
        workflow_state: WorkflowState,
        mcp_server_args_preprocessor: Optional[callable],
        workspace_notices: list[str] | None = None,
        conversation_id: str | None = None,
        mcp_instructions: list[MCPServerInstructions] | None = None,
    ) -> tuple[str, dict | None]:
        """Prepare system prompt with output schema for workflow execution.

        Returns:
            Tuple of (system_prompt, output_schema)
        """
        system_prompt = (
            workflow_assistant.system_prompt
            if workflow_assistant.system_prompt
            else cls.get_system_prompt(assistant, user_id=user.id, current_user=user.full_name)
        )

        if getattr(assistant, "skill_ids", None):
            system_prompt = f"{system_prompt}{cls._skills_suffix}"

        output_schema = None
        if workflow_state and workflow_state.output_schema:
            schema = str(workflow_state.output_schema)
            if mcp_server_args_preprocessor:
                schema = mcp_server_args_preprocessor(schema, None)

            # If output_schema is simple json example, we use it as example
            # but for real JSON schemas we enforce structured outputs
            output_schema = cls.load_and_validate_schema(schema)

            output_schema_prompt = (
                cls.suggested_json_prompt.format(schema=schema)
                if output_schema
                else cls.json_prompt.format(schema=schema)
            )
            system_prompt = f"{system_prompt}\n{output_schema_prompt}"

        system_prompt = cls._append_mcp_instructions(system_prompt, mcp_instructions, conversation_id)

        return cls._append_workspace_notices(system_prompt, workspace_notices), output_schema

    @classmethod
    def _select_agent_class_for_workflow(cls, assistant: Assistant, llm_model: str) -> type:
        """Select appropriate agent class for workflow execution."""
        condition = (
            config.ENABLE_LANGGRAPH_AITOOLS_AGENT
            and not BedrockOrchestratorService.is_bedrock_assistant(assistant)  # type: ignore
            and llm_model not in llm_service.get_react_llms()
        )
        return LangGraphAgent if condition else AIToolsAgent

    @staticmethod
    def _workflow_user_model(model: str, user: User, project_name: str | None, is_global: bool) -> str:
        """The model a workflow assistant runs on for this user: chosen under a cohort limit, else the user's
        override when one applies, else the given model."""
        user_id = getattr(user, "id", None)
        access = cohort_model_access(user_id, project_name, is_global, context="workflow_assistant")
        if access is not None:
            return access.choose([model], context="workflow_assistant")
        override = ModelAvailabilityService.resolve_user_override_model(
            model, user_id, project_name, is_global=is_global
        )
        return override or model

    @classmethod
    def build_agent_for_workflow(  # noqa: PLR0913 - one argument per workflow execution option
        cls,
        user_input: str,
        user: User,
        request_uuid: str,
        workflow_assistant: WorkflowAssistant,
        workflow_state: WorkflowState = None,
        tool_callbacks: list[BaseCallbackHandler] = None,
        thread_generator: MessageQueue = None,
        file_names: Optional[list[str]] = None,
        resume_execution: bool = False,
        execution_id: str = None,
        project_name: str = None,
        mcp_server_args_preprocessor: Optional[callable] = None,
        request_headers: dict[str, str] | None = None,
        trace_context=None,  # For workflow trace unification
        disable_cache: Optional[bool] = False,
        owner_user_id: str | None = None,
        is_global: bool = False,
        headroom_layers: WorkflowHeadroomLayers | None = None,
    ):
        # Load and configure assistant for workflow execution
        assistant = cls._load_and_configure_workflow_assistant(
            workflow_assistant, user, project_name, execution_id, owner_user_id=owner_user_id
        )
        ensure_runs(assistant, RunPath.workflow)
        # Billing follows the saved assistant itself (rows 1-8 for the user who started the run); only an inline
        # assistant belongs to the marketplace workflow and is billed as global (EPMCDME-16625 rows 10-11).
        billing_asset = assistant
        if is_global and not assistant.is_global:
            assistant = assistant.model_copy(update={"is_global": True})
            if not workflow_assistant.assistant_id:
                billing_asset = assistant

        # The user's model override (feature-flag gated) wins over whatever the node or project resolved,
        # same as chat. LangGraphAgent uses llm_model as given, so it must be settled before the agent is built.
        assistant.llm_model_type = cls._workflow_user_model(assistant.llm_model_type, user, project_name, is_global)

        llm_model = llm_service.resolve_disabled_model(
            assistant.llm_model_type, assistant.project, is_global=assistant.is_global
        )
        assistant.llm_model_type = llm_model
        is_react = assistant.is_react

        logger.info(
            f"Building agent for Workflow. Started. "
            f"AssistantId={assistant.id}, "
            f"AssistantName={assistant.name}, "
            f"LLM={llm_model}, "
            f"AssistantContext={assistant.context}, "
            f"User={user.name}, "
            f"execution_id: {execution_id}, "
            f"request_uuid: {request_uuid}"
        )

        set_llm_context(billing_asset, None, user, credentials_asset=assistant)
        set_disable_prompt_cache(disable_cache)

        # Build request with workflow context
        request = AssistantChatRequest(
            conversation_id=execution_id,
            text=user_input,
            file_names=file_names,
            resume_execution=resume_execution,
            # Pass workflow execution_id as context for MCP tools
            # This enables MCP servers to track tool invocations within workflow executions
            workflow_execution_id=execution_id,
            tools_config=cls.prepare_tools_config_from_toolkits(assistant.toolkits),
            disable_cache=disable_cache,
        )

        # Stage 1.5: an assistant node backed by a real standalone assistant reuses the per-assistant
        # integration mapping the user configured in the assistant view (same record, same gate, same
        # three-state resolution as chat). Inline/virtual assistants (no assistant_id) and tool nodes
        # are out of scope — they have no persistent assistant to key a mapping on, so the merge is
        # skipped and their credential resolution stays unchanged.
        if workflow_assistant.assistant_id:
            cls._apply_marketplace_tool_mappings(assistant, user, request)

        file_objects = build_unique_file_objects_list(
            file_names=request.file_names, conversation_id=request.conversation_id, history_index=request.history_index
        )

        # Same preparation as the chat path: skill files first, notices go to the prompt below.
        workspace_notices = prepare_skill_workspace(assistant, request, user)

        # One root context per node build: its holder serves this node's tools and its sub-assistants alike.
        model_check = ModelCheck.for_asset(project_name, is_global)
        build_context = SubagentBuildContext.root(BuildChannel.WORKFLOW, model_check=model_check)
        agent_model_check = ModelCheck(model_check.project, router=llm_model)

        # Get tools for workflow execution
        try:
            agent_tools = ToolkitService.collect_agent_tools(
                assistant=assistant,
                request=request,
                user=user,
                llm_model=llm_model,
                request_uuid=request_uuid,
                is_react=is_react,
                thread_generator=thread_generator,
                exclude_extra_context_tools=workflow_assistant.exclude_extra_context_tools,
                mcp_server_args_preprocessor=mcp_server_args_preprocessor,
                file_objects=file_objects,
                request_headers=request_headers,
                owner_user_id=owner_user_id,
                shared_file_text=build_context.shared_file_text,
                model_check=agent_model_check,
            )
        except ToolException as exc:
            raise ValueError(exc)
        tools = agent_tools.tools

        # Same aggregate per-user OAuth connect gate as the chat path: prompt for every unconnected
        # provider together before the node runs (BaseNode surfaces MCPAuthenticationRequiredException).
        from codemie.service.tools.oauth_connect_gate import enforce_oauth_connected

        enforce_oauth_connected(tools, user.id)

        # Apply tool output token limits if specified
        if workflow_assistant.limit_tool_output_tokens:
            cls.propagate_token_limit(
                assistant,
                tools,
                workflow_assistant.limit_tool_output_tokens,
                source="workflow limit_tool_output_tokens",
            )

        # Prepare system prompt with output schema
        system_prompt, output_schema = cls._prepare_workflow_system_prompt(
            workflow_assistant,
            assistant,
            user,
            workflow_state,
            mcp_server_args_preprocessor,
            workspace_notices=workspace_notices,
            conversation_id=execution_id,
            mcp_instructions=agent_tools.mcp_instructions,
        )

        # Select agent class based on configuration
        agent_class = cls._select_agent_class_for_workflow(assistant, llm_model)

        # Build common agent initialization parameters
        agent_kwargs = {
            "agent_name": assistant.name,
            "description": assistant.description,
            "tools": tools,
            "request": request,
            "system_prompt": system_prompt,
            "request_uuid": request_uuid,
            "user": user,
            "is_react": is_react,
            "llm_model": llm_model,
            "output_schema": output_schema,
            "temperature": assistant.temperature,
            "effort": assistant.effort,
            "thread_generator": thread_generator,
            "stream_steps": False,
            "callbacks": tool_callbacks or [],
            "assistant": assistant,
            "trace_context": trace_context,  # For workflow trace unification
            "model_check": agent_model_check,
        }

        # Configure LangGraph-specific parameters if needed (reusing helper from build_agent)
        if agent_class == LangGraphAgent:
            cls._configure_langgraph_agent(
                agent_kwargs,
                assistant,
                user,
                request,
                request_uuid,
                thread_generator,
                llm_model,
                False,
                resolved_policy=LangGraphAssistantBuilder.resolve_tool_policy(
                    assistant, request, allow_tool_confirmation=False
                ),
                build_context=build_context,
            )
            # The agent re-applies the LLM context on every invocation; keep it on the saved assistant.
            agent_kwargs["billing_assistant"] = billing_asset
            layers = headroom_layers or WorkflowHeadroomLayers()
            if (headroom_config := resolve_headroom_config(assistant, layers.node, layers.workflow)) is not None:
                agent_kwargs["headroom_config"] = headroom_config

        agent = agent_class(**agent_kwargs)

        logger.info(
            f"Building agent. Finished. "
            f"AssistantId={assistant.id}, "
            f"AssistantName={assistant.name}, "
            f"AssistantContext={assistant.context}, "
            f"UserId={user.id}, "
            f"request_uuid: {request_uuid}. "
            f"Result=["
            f"agent_name={agent.agent_name},"
            f"llm_model={agent.llm_model}]"
        )
        return agent

    @staticmethod
    def _decrypt_assistant_prompt_variables(assistant: Assistant):
        """
        Decrypt sensitive prompt variable default values in the assistant definition.
        Modifies the assistant object in place.

        Args:
            assistant: The assistant object whose prompt variables should be decrypted
        """
        from codemie.service.encryption.encryption_factory import EncryptionFactory

        if not assistant.prompt_variables:
            return

        encryption_service = EncryptionFactory().get_current_encryption_service()

        for var in assistant.prompt_variables:
            if getattr(var, 'is_sensitive', False) and var.default_value:
                try:
                    logger.debug(f"Decrypting sensitive prompt variable: {var.key}")
                    var.default_value = encryption_service.decrypt(var.default_value)
                except Exception as e:
                    logger.error(f"Failed to decrypt sensitive prompt variable '{var.key}': {str(e)}", exc_info=True)
                    # Keep encrypted value to avoid breaking the prompt entirely
                    # The user will see an error in logs but the assistant will still function

    @staticmethod
    def _existing_context_keys(project: str, names: set[str]) -> set[tuple[str, ContextType]]:
        with Session(IndexInfo.get_engine()) as session:
            statement = select(IndexInfo.repo_name, IndexInfo.index_type).where(
                and_(IndexInfo.project_name == project, IndexInfo.repo_name.in_(names))
            )
            existing = session.exec(statement).all()
        return {(repo_name, Context.index_info_type_from_index_type(index_type)) for repo_name, index_type in existing}

    @classmethod
    def drop_missing_context(cls, assistant: Assistant) -> list[Context]:
        """Drop datasources that no longer exist in the assistant's project. In memory only."""
        if not assistant.context:
            return []
        existing = cls._existing_context_keys(assistant.project, {ctx.name for ctx in assistant.context})
        kept, dropped = [], []
        for ctx in assistant.context:
            (kept if (ctx.name, ctx.context_type) in existing else dropped).append(ctx)
        assistant.context = kept
        return dropped
