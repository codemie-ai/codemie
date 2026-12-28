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

from copy import deepcopy
from functools import partial
from typing import Any, Callable

from codemie.configs import config
from codemie.configs.logger import logger
from codemie.core.not_given import NOT_GIVEN, ToolSelectionLimit
from codemie.core.models import AssistantChatRequest, ToolCallPolicy
from codemie.core.utils import dedupe_preserve_order
from codemie.core.thread import MessageQueue
from codemie.rest_api.models.assistant import Assistant
from codemie.rest_api.security.user import User

from codemie.service.assistant.subagent_build import (  # noqa: F401 - re-exported for the build's callers
    BuildChannel,
    ResolvedToolPolicy,
    SubagentBuildContext,
    SubagentHandle,
    built_subagent_descriptions,
)
from codemie.service.external_agent.kinds import ExternalAgentRefused
from codemie.service.mcp.models import MCPToolLoadException
from codemie.service.skills.skill_contributions import SkillContributionsResolver
from codemie.service.subagents.builtin_subagents_registry import BuiltinSubagentsRegistry
from codemie.service.subagents.builtin_subagents import BuiltinSubagent


class LangGraphAssistantBuilder:
    @staticmethod
    def _coerce_list(value: Any) -> list[Any]:
        """Best-effort coercion for optional list-like fields.

        In production these fields are `list[...]` or `None`.
        In unit tests, `Mock(spec=...)` unset attrs often return another Mock
        which is truthy but not iterable in the intended way.
        """
        if value is None:
            return []
        if isinstance(value, list):
            return value
        if isinstance(value, tuple | set):
            return list(value)
        return []

    @staticmethod
    def _safe_get_runtime_attr(obj: Any, name: str, default: Any = None) -> Any:
        """Safely read runtime-only attrs from SQLModel/Pydantic objects.

        Pydantic v2 stores underscore attrs in `__pydantic_private__`. Under some
        SQLModel/SQLAlchemy construction paths, `__pydantic_private__` may be
        `None`, and plain `getattr(obj, "_foo")` can crash with
        `TypeError: 'NoneType' object is not subscriptable` (via Pydantic's
        `BaseModel.__getattr__`).

        We avoid `getattr(obj, name)` and read from `__dict__` /
        `__pydantic_private__` directly.
        """
        dct = getattr(obj, "__dict__", None)
        if isinstance(dct, dict) and name in dct:
            return dct[name]

        private = getattr(obj, "__pydantic_private__", None)
        if isinstance(private, dict) and name in private:
            return private[name]

        return default

    @staticmethod
    def resolve_tool_policy(
        assistant: Assistant, request: AssistantChatRequest, *, allow_tool_confirmation: bool
    ) -> ResolvedToolPolicy:
        """Resolve the effective tool-call policy of ``assistant`` for this request (once per build)."""
        from codemie.service.tool_permissions_service import ToolPermissionsService

        permissions = ToolPermissionsService().get_effective_permissions(
            assistant,
            tool_call_policy_override=request.tool_call_policy,
        )
        return ResolvedToolPolicy(
            policy=permissions.tool_call_policy,
            requires_confirmation=(
                allow_tool_confirmation and permissions.tool_call_policy != ToolCallPolicy.AUTO_APPROVE
            ),
        )

    @staticmethod
    def _coerce_builtin_subagents(items: list[Any] | None) -> list[BuiltinSubagent]:
        """Coerce a mixed list (strings/enums) into BuiltinSubagent values.

        DB JSONB fields often come back as plain strings; API requests are parsed
        as enums. This helper makes runtime logic tolerant to both.
        """
        # In production `items` is expected to be list-like (or None).
        # In unit tests, `Mock(spec=...)` unset attrs often return a Mock which is
        # truthy but not iterable in the intended sense.
        if items is None or isinstance(items, bool):
            return []
        if not isinstance(items, list | tuple | set):
            return []

        result: list[BuiltinSubagent] = []
        for item in items:
            if isinstance(item, BuiltinSubagent):
                result.append(item)
                continue
            try:
                result.append(BuiltinSubagent(str(item)))
            except Exception:
                # Ignore unknown/invalid entries for backward/forward compatibility.
                continue
        return result

    @classmethod
    def _merge_skill_builtin_subagents(cls, assistant: Assistant) -> list[BuiltinSubagent]:
        base = cls._coerce_builtin_subagents(getattr(assistant, "enabled_builtin_subagents", None) or [])

        # Builtin subagent clones inherit skills for tools/context, but must not
        # re-enable builtin subagents via skills (would cause recursive subagent creation).
        if cls._safe_get_runtime_attr(assistant, "_runtime_disable_skill_builtin_subagents", False) is True:
            return dedupe_preserve_order(base)

        skill_ids = cls._coerce_list(getattr(assistant, "skill_ids", None))
        if not skill_ids:
            return dedupe_preserve_order(base)

        skills = SkillContributionsResolver.resolve_skills_for_assistant(assistant)
        merged = list(base)
        for skill in skills:
            merged.extend(cls._coerce_builtin_subagents(getattr(skill, "enabled_builtin_subagents", None) or []))
        return dedupe_preserve_order(merged)

    @staticmethod
    def _make_unique_builtin_agent_name(base_name: str, existing_names: set[str]) -> str:
        # NOTE: mutates existing_names as an accumulator / name registry.
        if base_name not in existing_names:
            existing_names.add(base_name)
            return base_name

        idx = 2
        while True:
            candidate = f"{base_name}__{idx}"
            if candidate not in existing_names:
                existing_names.add(candidate)
                return candidate
            idx += 1

    @classmethod
    def _build_builtin_subagent_executor(
        cls,
        *,
        parent: Assistant,
        builtin: BuiltinSubagent,
        user: User,
        request: AssistantChatRequest,
        request_uuid: str,
        thread_generator: MessageQueue,
        resolved_model: str | None,
        agent_name: str,
        build_context: SubagentBuildContext,
    ) -> SubagentHandle:
        """Create a compiled executor for a builtin subagent.

        The subagent inherits everything from the parent assistant except:
        - assistant_ids (no nested assistants)
        - enabled_builtin_subagents (no builtin recursion)
        - system_prompt (builtin-specific prompt from config)
        - llm_model_type: the clone runs on ``resolved_model``, the model the parent was resolved to.
          It is already allowed where the parent runs, so the clone's own resolution returns it unchanged.
        """
        from codemie.service.tools.assistant_factory import AssistantFactory

        builtin_system_prompt = BuiltinSubagentsRegistry.get_system_prompt(builtin)

        # Clone parent assistant config cheaply (no full serialize/validate pass), then override.
        child_assistant = parent.model_copy(deep=False)
        child_assistant.id = None
        child_assistant.name = agent_name
        child_assistant.assistant_ids = []
        child_assistant.enabled_builtin_subagents = []
        child_assistant.system_prompt = builtin_system_prompt
        if resolved_model:
            child_assistant.llm_model_type = resolved_model
        # Shallow copy shares these with the parent and siblings; build_agent/ToolkitService may
        # mutate them in place, which races once builtin builds run concurrently.
        child_assistant.toolkits = deepcopy(parent.toolkits)
        child_assistant.mcp_servers = deepcopy(parent.mcp_servers)
        child_assistant.context = deepcopy(parent.context)

        # Mark as builtin clone and disable skill-contributed builtins at runtime to prevent recursion.
        child_assistant._runtime_builtin_subagent = builtin
        child_assistant._runtime_disable_skill_builtin_subagents = True

        return AssistantFactory(
            assistant=child_assistant,
            user=user,
            request=request,
            request_uuid=request_uuid,
            thread_generator=thread_generator,
            build_context=build_context.child(),
        ).build()

    @classmethod
    def create_subagent_executors(
        cls,
        assistant: Assistant,
        user: User,
        request: AssistantChatRequest,
        request_uuid: str,
        thread_generator: MessageQueue,
        llm_model: str,
        build_context: SubagentBuildContext,
    ) -> list[SubagentHandle]:
        """Build the sub-assistants of ``assistant``, custom and builtin, on one shared pool."""
        effective_builtins = cls._merge_skill_builtin_subagents(assistant)

        if not assistant.assistant_ids and not effective_builtins:
            return []

        from codemie.core.exception_formatting import describe_exception
        from codemie.service.tools.assistant_factory import (
            collect_custom_executors,
            custom_build_jobs,
            is_fatal_custom_failure,
            prepare_assistants,
            run_builds,
        )

        assistant_ids = list(assistant.assistant_ids or [])

        logger.debug(
            f"Creating subagent executors for {len(assistant_ids)} sub-assistants and "
            f"{len(effective_builtins)} builtin subagents"
        )

        # Children get the caller's request as is: request.llm_model is the user's pick, never the
        # parent's resolved model, so each sub-assistant resolves its own model: under its own project, or
        # for a cohort-limited user in a workflow under the workflow's project.
        custom_assistants = prepare_assistants(assistant_ids, user, request, assistant)
        jobs = custom_build_jobs(custom_assistants, user, request, request_uuid, thread_generator, build_context)

        existing_names: set[str] = {sa.name for sa in custom_assistants if sa.name}

        # Names are allocated serially so they stay stable regardless of completion order.
        builtin_names: list[tuple[BuiltinSubagent, str]] = []
        for builtin in effective_builtins:
            agent_name = cls._make_unique_builtin_agent_name(f"__builtin__{builtin.value}", existing_names)
            builtin_names.append((builtin, agent_name))
            jobs.append(
                (
                    agent_name,
                    "builtin",
                    partial(
                        cls._build_builtin_subagent_executor,
                        parent=assistant,
                        builtin=builtin,
                        user=user,
                        request=request,
                        request_uuid=request_uuid,
                        thread_generator=thread_generator,
                        resolved_model=llm_model,
                        agent_name=agent_name,
                        build_context=build_context,
                    ),
                )
            )

        outcomes = run_builds(jobs, is_fatal_custom_failure)
        builtin_outcomes = outcomes[len(custom_assistants) :]
        try:
            handles = collect_custom_executors(custom_assistants, outcomes[: len(custom_assistants)])
        except (MCPToolLoadException, ExternalAgentRefused):
            # Custom and builtin jobs share one pool: a builtin submitted after the fatal custom job
            # can already have finished by the time the fatal outcome is detected above. There's no
            # teardown hook on a built SubagentHandle to release, so just surface what's being lost
            # instead of discarding it silently.
            discarded = [
                agent_name
                for (_, agent_name), (_, error) in zip(builtin_names, builtin_outcomes, strict=False)
                if error is None
            ]
            if discarded:
                logger.warning(
                    f"Discarding {len(discarded)} already-built builtin subagent executor(s) due to a "
                    f"fatal custom sub-assistant failure: {discarded}"
                )
            raise

        for (builtin, agent_name), (handle, error) in zip(builtin_names, builtin_outcomes, strict=False):
            if error is None:
                handles.append(handle)
            elif isinstance(error, MCPToolLoadException):
                # Builtin subagent failures stay non-fatal, but the log must still name the
                # subagent and the MCP server that broke it.
                error.attach_assistant_context(assistant_name=agent_name)
                logger.error(
                    f"Failed to create builtin subagent executor for {builtin.value} "
                    f"due to MCP server '{error.server_name}': {str(error.original_error)}"
                )
            else:
                logger.error(
                    f"Failed to create builtin subagent executor for {builtin.value}: {describe_exception(error)}"
                )

        logger.debug(f"Created {len(handles)} subagent executors")
        return handles

    @staticmethod
    def get_subagent_descriptions_with_contributions(assistant: Assistant, user: User) -> dict[str, str]:
        effective_builtins = LangGraphAssistantBuilder._merge_skill_builtin_subagents(assistant)

        assistant_ids = LangGraphAssistantBuilder._coerce_list(getattr(assistant, "assistant_ids", None))
        if not assistant_ids and not effective_builtins:
            return {}

        try:
            sub_assistants = Assistant.get_by_ids(user, assistant.assistant_ids, parent_assistant=assistant)
            descriptions = {
                sub_assistant.name: sub_assistant.description or f"Assistant {sub_assistant.name}"
                for sub_assistant in sub_assistants
            }

            existing_names = set(descriptions.keys())
            for builtin in effective_builtins:
                base_name = f"__builtin__{builtin.value}"
                agent_name = LangGraphAssistantBuilder._make_unique_builtin_agent_name(base_name, existing_names)
                descriptions[agent_name] = BuiltinSubagentsRegistry.get_display_name(builtin)

            logger.debug(f"Fetched descriptions for {len(descriptions)} subagents")
            return descriptions
        except Exception as error:
            logger.error(f"Failed to fetch subagent descriptions: {str(error)}")
            return {}

    @staticmethod
    def configure_agent_kwargs(
        agent_kwargs: dict[str, Any],
        assistant: Assistant,
        user: User,
        request: AssistantChatRequest,
        request_uuid: str,
        thread_generator: MessageQueue,
        llm_model: str,
        smart_tool_selection_enabled: bool,
        *,
        resolved_policy: ResolvedToolPolicy,
        build_context: SubagentBuildContext,
        tool_selection_limit: ToolSelectionLimit = NOT_GIVEN,
        create_subagent_executors: Callable[..., list[SubagentHandle]],
        get_subagent_descriptions: Callable[[Assistant, User], dict[str, str]],
    ) -> bool:
        """Fill the LangGraph-specific kwargs from the policy resolved by the caller.

        Returns ``tree_requires_confirmation``: this agent pauses its own calls, or any child's tree does.
        """
        agent_kwargs["smart_tool_selection_enabled"] = smart_tool_selection_enabled
        agent_kwargs["require_tool_confirmation"] = resolved_policy.requires_confirmation
        agent_kwargs["tool_call_policy"] = resolved_policy.policy
        # Every gate of the tree pauses only in a run that can be resumed; elsewhere it answers as unavailable.
        agent_kwargs["can_resume_pause"] = build_context.can_resume_pause
        # Not given: derive from the smart flag (None when ON, config limit when OFF),
        # so an omitted argument can never contradict the flag.
        if tool_selection_limit is NOT_GIVEN:
            tool_selection_limit = None if smart_tool_selection_enabled else config.TOOL_SELECTION_LIMIT
        # None is the uncapped smart-mode limit and is forwarded as-is (no numeric substitute).
        agent_kwargs["tool_selection_limit"] = tool_selection_limit

        handles = create_subagent_executors(
            assistant=assistant,
            user=user,
            request=request,
            request_uuid=request_uuid,
            thread_generator=thread_generator,
            llm_model=llm_model,
            build_context=build_context,
        )
        handles = list(handles or [])

        tree_requires_confirmation = resolved_policy.requires_confirmation or any(
            handle.tree_requires_confirmation for handle in handles or []
        )

        if handles:
            agent_kwargs["subagents"] = [handle.executor for handle in handles]
            agent_kwargs["subagent_agents"] = [handle.agent for handle in handles]
            # Use injected callback for descriptions (makes this helper testable and
            # keeps runtime behavior customizable by the caller).
            agent_kwargs["subagent_descriptions"] = built_subagent_descriptions(
                handles, get_subagent_descriptions(assistant, user)
            )
        agent_kwargs["tree_requires_confirmation"] = tree_requires_confirmation
        return tree_requires_confirmation
