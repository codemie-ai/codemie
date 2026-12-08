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

import contextlib
import json
from time import time
from typing import Any, List, Optional, Sequence, Tuple

import jinja2
from deprecated import deprecated
from langchain_classic.agents import AgentExecutor, create_tool_calling_agent, create_json_chat_agent
from langchain_classic.agents.format_scratchpad.tools import _create_tool_message
from langchain_classic.agents.output_parsers.tools import ToolAgentAction
from langchain_core.agents import AgentAction
from langchain_core.callbacks import BaseCallbackHandler
from langchain_core.messages import HumanMessage, AIMessage, ToolMessage, BaseMessage
from langchain_core.prompts import (
    ChatPromptTemplate,
    MessagesPlaceholder,
    SystemMessagePromptTemplate,
    HumanMessagePromptTemplate,
)
from langchain_core.tools import BaseTool
from pydantic import BaseModel, Field

from codemie.agents.agent_runtime_utils import (
    filter_history,
    is_unique_callback,
    preprocess_output_schema,
    serialize_inputs,
    serialize_messages,
    serialize_response,
    serialize_tool_calls,
    transform_history,
    truncate_log_value,
    with_captured_origin,
)
from codemie.agents.agent_callback_factory import build_tool_callbacks
from codemie.agents.callbacks.agent_streaming_callback import AgentStreamingCallback
from codemie.agents.callbacks.last_model_message_callback import LastModelMessageCallback
from codemie.agents.callbacks.tool_error_capture_callback import ToolErrorCaptureCallback
from codemie.agents.structured_tool_agent import create_structured_tool_calling_agent
from codemie.agents.tools.agent import WorkspaceAwareAgent
from codemie.agents.utils import (
    render_text_description_and_args,
    get_run_config,
    mark_trace_cancelled_by_hedging,
)
from codemie.chains.base import StreamedGenerationResult, GenerationResult
from codemie.chains.pure_chat_chain import PureChatChain
from codemie.configs import config
from codemie.configs.logger import logger, set_logging_info
from codemie.core.constants import (
    BackgroundTaskStatus,
    REQUEST_ID,
    USER_ID,
    USER_NAME,
    LLM_MODEL,
    AGENT_NAME,
    ASSISTANT_ID,
    PROJECT,
    OUTPUT_FORMAT,
)
from codemie.core.dependecies import get_llm_by_credentials
from codemie.core.empty_answer import (
    EMPTY_ANSWER_ERROR_CODE,
    EmptyAnswerInfo,
    describe_final_message,
    is_empty_answer,
    record_empty_answer,
)
from codemie.core.error_constants import ErrorCode
from codemie.core.errors import AgentErrorDetails
from codemie.enterprise.litellm.proxy_router import handle_agent_exception
from codemie.service.monitoring.run_ids import run_id_metadata
from codemie.core.exceptions import MCPAuthenticationRequiredException
from codemie.core.models import ChatMessage, AssistantChatRequest
from codemie.core.thread import HedgingCancellationReason, ThreadedGenerator
from codemie.core.utils import extract_text_from_llm_output, calculate_tokens
from codemie_tools.base.codemie_tool import apply_assistant_tokens_limit
from codemie_tools.base.file_object import FileObject
from codemie.agents.aws_bedrock.agentcore_executor import AgentCoreExecutor
from codemie.agents.aws_bedrock.bedrock_agent_executor import BedrockAgentExecutor
from codemie.rest_api.models.assistant import Assistant, AssistantType
from codemie.rest_api.security.user import User
from codemie.service.background_tasks_service import BackgroundTasksService
from codemie.service.conversation.history_compaction_service import ConversationHistoryCompactionService
from codemie.service.constants import AI_AGENT_CONVERSATION_REPLAY_V2_ENABLED_KEY
from codemie.service.dynamic_config_service import DynamicConfigService
from codemie.service.llm_service.llm_service import llm_service
from codemie.service.mcp.models import MCPToolInvocationResponse
from codemie.service.file_service.link_check import append_link_warning, storage_file_exists
from codemie.service.file_service.sandbox_links import collect_tool_tokens, collect_user_tokens
from codemie.service.spend.origin_context import current_origin
from codemie.service.spend.traffic_class import TrafficOrigin
from codemie.templates.agents.assistant_base import (
    escape_template_braces,
    json_react_template_v2,
    user_prompt,
    markdown_response_prompt,
)


class InvalidPromptTemplate(Exception):
    pass


class TaskResult(BaseModel):
    result: str
    success: bool
    intermediate_steps: list = Field(default_factory=list)
    original_exc: Optional[Any] = None
    truncated: bool = False

    @classmethod
    def failed_result(cls, result: str, original_exc: Any, truncated: bool = False):
        return cls(result=result, success=False, original_exc=original_exc, truncated=truncated)

    @classmethod
    def from_agent_response(cls, response, truncated: bool = False):
        if isinstance(response, GenerationResult):
            result = response.generated
            # Serialize objects from structured outputs as  strings to pass to the next step.
            if isinstance(response.generated, dict):
                result = json.dumps(response.generated)
            elif isinstance(response.generated, BaseModel):
                result = response.generated.model_dump_json()
            return cls(result=result or '', success=response.success, truncated=truncated)

        # Determine the result and success
        if 'output' in response:
            result = extract_text_from_llm_output(response['output'])
            success = True
            if 'intermediate_steps' in response:
                return cls(
                    result=result,
                    success=success,
                    intermediate_steps=response['intermediate_steps'],
                    truncated=truncated,
                )
        elif 'generated' in response:
            result = response['generated']
            success = True
        else:
            result = ''
            success = False
        return cls(result=result, success=success, truncated=truncated)


def get_react_json_prompt_template(system_prompt):
    messages = [
        SystemMessagePromptTemplate.from_template(escape_template_braces(system_prompt) + json_react_template_v2),
        MessagesPlaceholder("chat_history", optional=True),
        MessagesPlaceholder(variable_name="messages", optional=True),
        HumanMessagePromptTemplate.from_template(user_prompt),
        MessagesPlaceholder("agent_scratchpad"),
    ]
    return ChatPromptTemplate.from_messages(messages)


def _observation_text(observation: Any) -> str:
    """The text of a tool observation: a string, or the non-image text items of an MCP response."""
    if isinstance(observation, str):
        return observation
    if isinstance(observation, MCPToolInvocationResponse):
        return "\n".join(str(item) for item in observation.content if not item.is_image())
    return str(observation)


class AIToolsAgent(WorkspaceAwareAgent):
    #: The origin in force where this agent was built, replayed on the thread that runs it. Class
    #: level so an agent assembled without `__init__` still answers None rather than raising.
    _origin: TrafficOrigin | None = None

    @staticmethod
    def _is_conversation_replay_v2_enabled() -> bool:
        return DynamicConfigService.get_bool_value_safe(
            AI_AGENT_CONVERSATION_REPLAY_V2_ENABLED_KEY,
            default=config.AI_AGENT_CONVERSATION_REPLAY_V2_ENABLED,
        )

    def __init__(  # noqa: PLR0913 - effort joins a signature that was already over the limit
        self,
        agent_name: str,
        description: str,
        tools: list[BaseTool],
        request: AssistantChatRequest,
        system_prompt: str,
        request_uuid: str,
        user: User,
        llm_model: str,
        output_schema: Optional[dict | BaseModel] = None,
        temperature: Optional[float] = None,
        top_p: Optional[float] = None,
        effort: str | None = None,
        is_react: bool = False,
        callbacks=None,
        verbose: bool = config.verbose,
        recursion_limit: int = config.AI_AGENT_RECURSION_LIMIT,
        thread_generator: ThreadedGenerator = None,
        stream_steps: bool = True,
        handle_tool_error: bool = True,
        throw_truncated_error: bool = False,
        assistant: Optional[Assistant] = None,
        trace_context=None,  # For workflow trace unification
    ):
        self.agent_name = agent_name
        self.description = description
        self.tools = tools
        self.request = request
        self.recursion_limit = recursion_limit
        self.system_prompt = system_prompt
        self.thread_generator = thread_generator
        self.user = user
        self.llm_model = llm_model
        self.temperature = temperature
        self.top_p = top_p
        self.effort = effort
        self.request_uuid = request_uuid
        self.conversation_id = request.conversation_id
        self.handle_tool_error = handle_tool_error
        self.throw_truncated_error = throw_truncated_error
        self.callbacks = callbacks
        self.thread_context: dict | None = None
        self.output_schema = self._preprocess_output_schema(output_schema) if output_schema else None
        self.assistant = assistant
        self.trace_context = trace_context  # Store for trace unification
        self._origin = current_origin()
        self._resolved_llm_model: Optional[str] = None
        self.tool_error_callback = (
            ToolErrorCaptureCallback(agent_name=agent_name) if self._is_conversation_replay_v2_enabled() else None
        )
        self.last_model_message_callback = LastModelMessageCallback()

        set_logging_info(
            uuid=request_uuid,
            user_id=user.id,
            conversation_id=self.conversation_id,
            username=user.username,
        )
        self.agent_name = agent_name
        self.verbose = verbose
        self.is_react = is_react
        self.stream_steps = stream_steps
        self.agent_executor = self.init_agent()

    def _is_unique_callback(self, callbacks: List[BaseCallbackHandler], candidate) -> bool:
        """Check if callback of this type doesn't exist in the list."""
        return is_unique_callback(callbacks, candidate)

    @staticmethod
    def _preprocess_output_schema(output_schema: dict | BaseModel) -> dict | BaseModel:
        return preprocess_output_schema(output_schema)

    def configure_callbacks(self, llm) -> List[BaseCallbackHandler]:
        callbacks = build_tool_callbacks(
            self.callbacks,
            thread_generator=self.thread_generator,
            stream_steps=self.stream_steps,
            tool_error_callback=self.tool_error_callback,
        )
        if self._is_unique_callback(callbacks, self.last_model_message_callback):
            callbacks.append(self.last_model_message_callback)

        # Update LLM callbacks
        if hasattr(llm, 'callbacks') and llm.callbacks is not None:
            llm.callbacks.extend(callbacks)
        else:
            llm.callbacks = callbacks

        return callbacks

    def init_agent(self):
        if self.assistant and self.assistant.type == AssistantType.BEDROCK_AGENT:
            return BedrockAgentExecutor(
                assistant=self.assistant,
                conversation_id=self.conversation_id,
                history_fn=lambda: self.request.history,
            )

        if self.assistant and self.assistant.type == AssistantType.BEDROCK_AGENTCORE_RUNTIME:
            return AgentCoreExecutor(
                assistant=self.assistant,
                conversation_id=self.conversation_id,
                history_fn=lambda: self.request.history,
                thread_generator=self.thread_generator,
            )

        llm = self._initialize_llm()
        callbacks = self.configure_callbacks(llm)

        if not self.tools:
            if self.output_schema:
                llm = llm.with_structured_output(self.output_schema)
            return self._create_fallback_agent(llm)

        if self.llm_model in llm_service.get_react_llms():
            agent = self._create_react_agent(llm)
        else:
            if self.output_schema:
                agent = self._create_structured_tool_calling_agent(llm)
            else:
                agent = self._create_tool_calling_agent(llm)

        # During agent creation the new tools can be added.
        self._configure_tools(callbacks)

        return AgentExecutor(
            agent=agent,
            tools=self.tools,
            verbose=self.verbose,
            max_iterations=self.recursion_limit,
            handle_parsing_errors=True,
            max_execution_time=None,  # Returning this back, but it is kind a dangerous option
            callbacks=callbacks,
            return_intermediate_steps=True,
        )

    def _resolve_llm_model(self) -> str:
        """Resolve the model name to use, applying the assistant's project-level
        model-availability/fallback rules.

        Keeps callers like get_llm_by_credentials decoupled from project
        resolution: they just build an LLM for an already-resolved model name.
        Memoized so every caller (LLM init, metadata tagging, run config) sees
        the same resolved model within this agent instance.
        """
        if self._resolved_llm_model is not None:
            return self._resolved_llm_model

        if not self.assistant or not self.assistant.project:
            self._resolved_llm_model = self.llm_model
            return self._resolved_llm_model

        from codemie.service.llm.model_availability_service import ModelAvailabilityService, ProjectModelPolicy

        resolved_model = ModelAvailabilityService.resolve_user_override_model(
            requested_model=self.llm_model,
            user_id=getattr(self.user, "id", None),
            project_name=self.assistant.project,
            is_global=self.assistant.is_global,
        )
        if not resolved_model:
            policy = ProjectModelPolicy.for_project(self.assistant.project, self.assistant.is_global)
            resolved_model = policy.choose([self.llm_model], context="assistant_agent") or self.llm_model
        resolved_model = llm_service.resolve_disabled_model(
            resolved_model, self.assistant.project, is_global=self.assistant.is_global
        )
        self._resolved_llm_model = resolved_model
        return self._resolved_llm_model

    def _load_assistant_project(self):
        """Load the assistant's project Application record.

        Returns None for global assistants or when the project lookup fails.
        """
        if not (self.assistant and self.assistant.project and not self.assistant.is_global):
            return None

        from codemie.core.models import Application

        try:
            return Application.find_by_id(self.assistant.project)
        except Exception as e:
            logger.debug(f"Failed to load project for fallback: {e}")
            return None

    def _initialize_llm(self):
        llm_model = self._resolve_llm_model()

        return get_llm_by_credentials(
            llm_model=llm_model,
            temperature=self.temperature,
            top_p=self.top_p,
            request_id=self.request_uuid,
            fallback_to_default=True,
            effort=self.effort,
        )

    def _create_fallback_agent(self, llm):
        project = self._load_assistant_project()

        agent = PureChatChain(
            request=self.request,
            system_prompt=self._get_system_prompt(from_request=True),
            llm_model=self._resolve_llm_model(),
            llm=llm,
            thread_generator=self.thread_generator,
            user=self.user,
            agent_name=self.agent_name,
            project=project,
        )
        logger.debug(f"LLMChain initialized for {self.agent_name} as fallback")
        return agent

    def _get_system_prompt(self, from_request: bool = False):
        system_prompt = self.system_prompt

        if from_request:
            system_prompt = self.request.system_prompt or system_prompt

        if config.LLM_REQUEST_ADD_MARKDOWN_PROMPT:
            system_prompt = system_prompt + " " + markdown_response_prompt

        return system_prompt

    def _configure_tools(self, callbacks):
        tool_metadata = {
            REQUEST_ID: self.request_uuid,
            USER_ID: self.user.id,
            USER_NAME: self.user.name,
            LLM_MODEL: self.llm_model,
            AGENT_NAME: self.agent_name,
            # The id travels beside the name because the name is mutable: a tool-usage table keyed
            # on `agent_name` re-buckets its whole history the moment an assistant is renamed.
            # `langgraph_agent._configure_tools` has always sent it; this path had not, so the
            # attribute was present for some assistants and absent for others.
            ASSISTANT_ID: self.assistant.id if self.assistant else None,
            PROJECT: self.assistant.project if self.assistant else None,
            **(self.request.metadata or {}),
            **run_id_metadata(self.assistant),
        }
        for tool in self.tools:
            tool.callbacks = callbacks

            if hasattr(tool, 'metadata') and tool.metadata:
                tool.metadata.update(tool_metadata)
            else:
                tool.metadata = tool_metadata

            if hasattr(tool, OUTPUT_FORMAT):
                tool.metadata[OUTPUT_FORMAT] = tool.output_format

            if hasattr(tool, 'throw_truncated_error'):
                tool.throw_truncated_error = self.throw_truncated_error

            apply_assistant_tokens_limit(tool, self.assistant.tools_tokens_size_limit if self.assistant else None)

            tool.handle_tool_error = self.handle_tool_error

    def _create_react_agent(self, llm):
        return create_json_chat_agent(
            llm=llm,
            tools=self.tools,
            tools_renderer=render_text_description_and_args,
            prompt=get_react_json_prompt_template(self.system_prompt),
            # This stop sequence is shorter due to Boto3's limitations regarding end sequences.
            stop_sequence=["\nObserva"],
        )

    def _create_structured_tool_calling_agent(self, llm):
        return (
            create_structured_tool_calling_agent(
                llm,
                tools=self.tools,
                prompt=self.get_prompt_template(),
                structured_output=self.output_schema,
            )
            | self._do_nothing
        )

    def _create_tool_calling_agent(self, llm):
        return (
            create_tool_calling_agent(
                llm=llm,
                tools=self.tools,
                prompt=self.get_prompt_template(),
                message_formatter=_format_to_tool_messages,
            )
            | self._do_nothing
        )

    def is_pure_chain(self) -> bool:
        return isinstance(self.agent_executor, PureChatChain)

    def _reports_empty_answer(self) -> bool:
        """Pure-chain and Bedrock/AgentCore turns keep their original chunks and status when the answer is empty."""
        return not isinstance(self.agent_executor, PureChatChain | BedrockAgentExecutor | AgentCoreExecutor)

    def get_thoughts_from_callback(self):
        if self.is_pure_chain():
            return []
        return next(
            (callback.thoughts for callback in self.agent_executor.callbacks if hasattr(callback, "thoughts")), []
        )

    def _get_inputs(self, input_text: str = "", history=None):
        if history is None:
            history = []
        input_task = input_text if input_text else self._task
        raw_history = history if history else self.request.history
        history = self._filter_history(self._transform_history(raw_history))
        if self._is_conversation_replay_v2_enabled():
            history = ConversationHistoryCompactionService.compact_messages(
                messages=history,
                llm_model=self._resolve_llm_model(),
                request_id=self.request_uuid,
            )
        inputs = {"input": input_task, "chat_history": history}
        logger.debug(
            f"AIToolsAgent input payload. Agent={self.agent_name}, "
            f"Input={self._truncate_log_content(input_task)}, "
            f"ChatHistory={self._serialize_messages_for_log(history)}"
        )

        return inputs

    # Replace with https://github.com/google/A2A/blob/main/samples/python/agents/langgraph/agent.py
    def invoke_with_a2a_output(self, query: str = "") -> dict:
        try:
            if self.is_pure_chain():
                response = self.agent_executor.generate().generated
            else:
                inputs = self._get_inputs(query)
                response = self._invoke_agent(inputs).get('output', '')
            return {"is_task_complete": True, "require_user_input": False, "content": response}
        except MCPAuthenticationRequiredException:
            raise
        except Exception as e:
            logger.error(f"Invoking agent. Agent={self.agent_name}. Result=Failed", exc_info=True)
            return {"is_task_complete": False, "require_user_input": True, "content": str(e)}

    def invoke(self, input: str = "", history=None, args=None) -> str | BaseModel | dict:
        if args is None:
            args = {}
        if history is None:
            history = []
        if self.is_pure_chain():
            response = self.agent_executor.generate()
            return response.generated
        try:
            inputs = self._get_inputs(input, history)
            inputs.update(args)
            response = self._invoke_agent(inputs)
            self._persist_generated_workspace_files(
                response=response,
                conversation_id=self.conversation_id,
                user=self.user,
                request_file_names=self.request.file_names,
            )
            return response.get("output", "")
        except MCPAuthenticationRequiredException:
            raise
        except Exception as e:
            logger.error(f"AI Agent run failed. Agent={self.agent_name}", exc_info=True)
            return self._get_user_error_message(e)

    def invoke_task(self, workflow_input: str = "", history=None, args=None) -> TaskResult:
        if args is None:
            args = {}
        if history is None:
            history = []
        filtered_history = self._filter_history(history)
        logger.debug(
            f"Invoking workflow task. Agent={self.agent_name}, "
            f"Input={self._truncate_log_content(workflow_input)}, "
            f"ChatHistory={self._serialize_messages_for_log(self._transform_history(filtered_history))}"
        )
        try:
            if self.is_pure_chain():
                inputs = {"question": workflow_input, "chat_history": filtered_history}
            else:
                inputs = {"input": workflow_input, "chat_history": filtered_history}
                inputs.update(args)

            response = self._invoke_agent(inputs)
            self._persist_generated_workspace_files(
                response=response,
                conversation_id=self.conversation_id,
                user=self.user,
                request_file_names=self.request.file_names,
            )
            return TaskResult.from_agent_response(response)
        except MCPAuthenticationRequiredException:
            raise
        except Exception as e:
            error_message = f"Invoking workflow task. Agent={self.agent_name}. Result=Failed"
            logger.error(error_message, exc_info=True)
            return TaskResult.failed_result(str(e), original_exc=e)

    def _invoke_agent(self, inputs):
        logger.debug(f"Invoking task. Agent={self.agent_name}. Inputs={self._serialize_inputs_for_log(inputs)}")
        if self.is_pure_chain():
            response = self.agent_executor.invoke(inputs)
        else:
            run_config = self._get_run_config()
            trace_ctx = run_config.pop("_trace_ctx", contextlib.nullcontext())
            with trace_ctx:
                response = self.agent_executor.invoke(inputs, config=run_config)

        logger.debug(f"Invoking task. Agent={self.agent_name}. Response={self._serialize_response_for_log(response)}")
        return response

    def _get_run_config(self):
        tags = ["execution_engine:assistant_agent"]

        # Get assistant version if available
        assistant_version = None
        if self.assistant and hasattr(self.assistant, 'version'):
            assistant_version = self.assistant.version

        return get_run_config(
            request=self.request,
            llm_model=self._resolve_llm_model(),
            agent_name=self.agent_name,
            conversation_id=self.conversation_id,
            username=self.user.username if self.user and self.user.username else None,
            additional_tags=tags,
            assistant_version=assistant_version,
            trace_context=self.trace_context,  # Pass trace context for workflow unification
            request_uuid=self.request_uuid,
        )

    @staticmethod
    def _serialize_messages_for_log(messages: list[Any]) -> str:
        return serialize_messages(messages)

    @staticmethod
    def _serialize_tool_calls_for_log(tool_calls: list[dict[str, Any]]) -> list[dict[str, str | None]]:
        return serialize_tool_calls(tool_calls)

    @staticmethod
    def _truncate_log_content(content: Any) -> str:
        return truncate_log_value(content)

    @classmethod
    def _serialize_inputs_for_log(cls, inputs: dict[str, Any]) -> str:
        return serialize_inputs(inputs, messages_key="chat_history")

    @classmethod
    def _serialize_response_for_log(cls, response: Any) -> str:
        return serialize_response(response)

    @with_captured_origin
    def generate(self, background_task_id: str = "") -> GenerationResult:
        start_time = time()
        try:
            if self.is_pure_chain():
                response = self.agent_executor.generate()
                output = response.generated
                token_used = calculate_tokens(output)
            else:
                inputs = self._get_inputs()
                response = self._invoke_agent(inputs)
                output = response.get('output', '')
                # Some LLMs (Bedrock, Anthropic with thinking) return a list of content blocks; keep the text blocks
                if isinstance(output, list) and len(output) > 0:
                    output = extract_text_from_llm_output(output)
                output = self._with_link_warning(output, self._step_observations(response), inputs)

                token_used = calculate_tokens(output)

            time_elapsed = time() - start_time
            if self._reports_empty_answer() and is_empty_answer(output) and not self._turn_cancelled():
                # EPMCDME-17344: an empty final answer is a failed turn with its own error text.
                record_empty_answer(self.llm_model, self._empty_answer_info())
                if background_task_id:
                    BackgroundTasksService().update(
                        task_id=background_task_id,
                        status=BackgroundTaskStatus.FAILED,
                        final_output=config.AGENT_MSG_EMPTY_ANSWER,
                    )
                return GenerationResult(
                    generated=config.AGENT_MSG_EMPTY_ANSWER,
                    time_elapsed=time_elapsed,
                    input_tokens_used=None,
                    tokens_used=None,
                    success=False,
                    agent_error=self._empty_answer_error_details(),
                    tool_errors=self._get_tool_errors(),
                )
            if background_task_id:
                BackgroundTasksService().update(
                    task_id=background_task_id, status=BackgroundTaskStatus.COMPLETED, final_output=output
                )

            self._persist_generated_workspace_files(
                response=output,
                conversation_id=self.conversation_id,
                user=self.user,
                request_file_names=self.request.file_names,
            )

            return GenerationResult(
                generated=output,
                time_elapsed=time_elapsed,
                input_tokens_used=None,
                tokens_used=token_used,
                success=True,
                tool_errors=self._get_tool_errors(),
            )
        except MCPAuthenticationRequiredException:
            raise
        except Exception as e:
            logger.error(f"AI Agent run failed. Agent={self.agent_name}", exc_info=True)
            error_output = self._get_user_error_message(e)
            time_elapsed = time() - start_time
            if background_task_id:
                BackgroundTasksService().update(
                    task_id=background_task_id, status=BackgroundTaskStatus.FAILED, final_output=error_output
                )
            return GenerationResult(
                generated=error_output,
                time_elapsed=time_elapsed,
                input_tokens_used=None,
                tokens_used=None,
                success=False,
                tool_errors=self._get_tool_errors(),
            )

    @with_captured_origin
    def stream(self, **_kwargs):
        """Stream the agent run. Accepts and ignores the include_tool_errors / error_detail_level keywords that
        the streaming handlers pass to every agent type (LangGraphAgent.stream uses them); errors here go
        through send_error_response."""
        set_logging_info(
            uuid=self.request_uuid,
            user_id=self.user.id,
            conversation_id=self.conversation_id,
            username=self.user.username,
        )

        if self.is_pure_chain():
            return self.agent_executor.stream()

        execution_start = time()
        chunks_collector = []

        auth_required_error: MCPAuthenticationRequiredException | None = None
        try:
            logger.info(f"Starting {self.agent_name} agent. request_uuid={self.request_uuid}")
            self._agent_streaming(chunks_collector)
            logger.info(f"Finish {self.agent_name} agent. request_uuid={self.request_uuid}")
            time_elapsed = time() - execution_start

            if (
                self._reports_empty_answer()
                and is_empty_answer("".join(chunks_collector))
                and not self._turn_cancelled()
            ):
                record_empty_answer(self.llm_model, self._empty_answer_info())
                self.thread_generator.send(self._build_empty_answer_result(time_elapsed).model_dump_json())
                return None

            self.thread_generator.send(
                StreamedGenerationResult(
                    generated="".join(chunks_collector),
                    generated_chunk="",
                    last=True,
                    time_elapsed=time_elapsed,
                    debug={},
                    context=self.thread_context,
                ).model_dump_json()
            )
        except MCPAuthenticationRequiredException as exception:
            auth_required_error = exception
            self.thread_generator.close(exception)
            raise
        except Exception as exception:
            self.send_error_response(
                self.thread_generator, self.thread_context, exception, execution_start, chunks_collector
            )

        finally:
            if auth_required_error is None:
                self.thread_generator.close()

    def _turn_cancelled(self) -> bool:
        """True when the turn was stopped by the user or cancelled by hedging; such a turn is not a failure."""
        generator = self.thread_generator
        if generator is None:
            return False
        return bool(generator.is_closed() or generator.cancellation_reason)

    def _empty_answer_info(self) -> EmptyAnswerInfo:
        message = self.last_model_message_callback.last_message
        return describe_final_message(message) if message is not None else EmptyAnswerInfo()

    @staticmethod
    def _empty_answer_error_details() -> AgentErrorDetails:
        return AgentErrorDetails(error_code=ErrorCode.AGENT_EMPTY_ANSWER, message=config.AGENT_MSG_EMPTY_ANSWER)

    def _build_empty_answer_result(self, time_elapsed: float) -> StreamedGenerationResult:
        return StreamedGenerationResult(
            generated=config.AGENT_MSG_EMPTY_ANSWER,
            generated_chunk="",
            last=True,
            time_elapsed=time_elapsed,
            context=self.thread_context,
            execution_error=EMPTY_ANSWER_ERROR_CODE,
            success=False,
            agent_error=self._empty_answer_error_details(),
        )

    def _agent_streaming(self, chunks_collector: List[str]):
        run_config = self._get_run_config()
        trace_ctx = run_config.pop("_trace_ctx", contextlib.nullcontext())
        with trace_ctx:
            inputs = self._get_inputs()
            stream = self.agent_executor.stream(inputs, config=run_config)
            observations: list[Any] = []
            for chunk in stream:
                if self.thread_generator.is_closed():
                    self._stop_closed_stream(stream)
                    break
                if not chunk:
                    continue
                observations.extend(getattr(step, "observation", None) for step in chunk.get("steps", []))
                AIToolsAgent.process_chunk(chunk, chunks_collector)
            else:
                answer = "".join(chunks_collector)
                warned = self._with_link_warning(answer, observations, inputs)
                if warned != answer:
                    chunks_collector.append(warned[len(answer) :])

    @staticmethod
    def _step_observations(response: Any) -> list[Any]:
        try:
            return [step[1] for step in response.get("intermediate_steps") or []]
        except Exception:  # noqa: BLE001 - observations only feed the warn-only link check
            return []

    @staticmethod
    def _with_link_warning(answer: Any, observations: list[Any], inputs: dict[str, Any]) -> Any:
        """Append the altered-link warning (EPMCDME-16172). Warn-only: any failure leaves the answer as it is.

        Provenance matches LangGraphAgent: one message list (replayed history, the current request, this run's
        tool observations) feeds the same two collectors, so both runtimes trust the same links.
        """
        if not isinstance(answer, str):
            return answer
        try:
            messages = list(inputs.get("chat_history") or [])
            if isinstance(inputs.get("input"), str):
                messages.append(HumanMessage(content=inputs["input"]))
            messages.extend(
                ToolMessage(content=_observation_text(observation), tool_call_id="") for observation in observations
            )
            return append_link_warning(
                answer,
                collect_tool_tokens(messages),
                collect_user_tokens(messages),
                file_exists=storage_file_exists,
            )
        except Exception:  # noqa: BLE001
            logger.debug("Link check skipped", exc_info=True)
            return answer

    def _stop_closed_stream(self, stream):
        cancelled_by_hedging = self.thread_generator.cancellation_reason == HedgingCancellationReason.FAST_PATH_WON
        # Demote BEFORE stream.close(): once closed, LangChain's spans
        # are ended and OTEL current-span becomes a NoOp — set_current_trace_io
        # and span.set_attribute would silently no-op. GeneratorExit is
        # registered as a Langfuse control-flow exception so on_chain_error
        # uses DEFAULT level and won't overwrite our earlier DEFAULT update.
        if cancelled_by_hedging:
            mark_trace_cancelled_by_hedging(
                user_input=self.request.text,
                request_uuid=self.thread_generator.request_uuid,
            )
        stream.close()
        reason = "cancelled by hedging fast-path" if cancelled_by_hedging else "user is disconnected"
        logger.info(f"Stopping agent {self.agent_name}, {reason}")

    @staticmethod
    def process_chunk(chunk, chunks_collector: List[str]):
        if "actions" in chunk:
            for action in chunk["actions"]:
                logger.info(f"Calling Tool: {action.tool}")
        elif "steps" in chunk:
            for step in chunk["steps"]:
                logger.debug(f"Tool Result: {step.observation}")
        elif "output" in chunk:
            AIToolsAgent.process_output(chunk["output"], chunks_collector)
        else:
            logger.error(f"Got tool error: {chunk.get('output')}")

    @staticmethod
    def process_output(output, chunks_collector: List[str]):
        logger.debug(f"Final result is: {output}")
        message = extract_text_from_llm_output(output)
        chunks_collector.append(message)

    @staticmethod
    def _transform_history(history: List[ChatMessage]) -> list:
        """Convert history to list of chain-compatible messages"""
        return transform_history(
            history,
            supports_rich_history=AIToolsAgent._is_conversation_replay_v2_enabled(),
        )

    @classmethod
    def _filter_history(cls, history: list) -> list:
        return filter_history(history, supports_rich_history=cls._is_conversation_replay_v2_enabled())

    def set_thread_context(self, context: dict, parent_thought_id: str):
        self.thread_context = context
        for callback in self.callbacks:
            if isinstance(callback, AgentStreamingCallback):
                callback.parent_id = parent_thought_id
                callback.context = context

    def get_prompt_template(self):
        llm_model = self._resolve_llm_model()

        llm_model_details = llm_service.get_model_details(llm_model, fallback_to_default=True)
        first_message = SystemMessagePromptTemplate.from_template(
            self._get_system_prompt(),
            template_format="jinja2",
        )
        if not llm_model_details.features.system_prompt:
            first_message = HumanMessagePromptTemplate.from_template(
                self._get_system_prompt(),
                template_format="jinja2",
            )
        try:
            messages = [
                first_message,
                MessagesPlaceholder("chat_history", optional=True),
                MessagesPlaceholder(variable_name="messages", optional=True),
                HumanMessagePromptTemplate.from_template("{{input}}", template_format="jinja2"),
                MessagesPlaceholder("agent_scratchpad"),
            ]
            return ChatPromptTemplate.from_messages(messages, template_format="jinja2")
        except jinja2.exceptions.TemplateSyntaxError:
            raise InvalidPromptTemplate

    @property
    def _task(self):
        if not self.request.file_names:
            return self.request.text

        file_names = [FileObject.from_encoded_url(name).name for name in self.request.file_names]
        return f"{self.request.text}{"\n Attached files: " + ", ".join(file_names)}"

    @property
    def _do_nothing(self):
        return lambda x: x

    def _get_user_error_message(self, error: Exception) -> str:
        error_response = handle_agent_exception(error)
        if config.HIDE_AGENT_STREAMING_EXCEPTIONS:
            return error_response.get_error().message
        return self.extended_error(error_response, error, hide_raw=True)

    def _get_tool_errors(self):
        if not self.tool_error_callback or not self.tool_error_callback.has_errors():
            return None
        return self.tool_error_callback.tool_errors


@deprecated
def _convert_mcp_response_to_tool_messages(agent_action, observation: MCPToolInvocationResponse) -> list[BaseMessage]:
    tool_text_messages = []
    tool_image_messages = []
    for item in observation.content:
        if item.is_image():
            image_model = item.model_dump()
            image_model = {k: v for k, v in image_model.items() if v is not None}
            tool_image_messages.append(image_model)
        else:
            tool_text_messages.append(str(item))
    result = []
    if tool_text_messages:
        result.append(
            ToolMessage(
                tool_call_id=agent_action.tool_call_id,
                content="\n".join(tool_text_messages),
                additional_kwargs={"name": agent_action.tool},
            )
        )
    if tool_image_messages:
        result.extend(HumanMessage([item]) for item in tool_image_messages)
    return result


@deprecated
def _create_tool_message_int(
    agent_action: ToolAgentAction, observation: MCPToolInvocationResponse | str
) -> list[BaseMessage]:
    """TODO: generate description"""

    if isinstance(observation, MCPToolInvocationResponse):
        return _convert_mcp_response_to_tool_messages(agent_action, observation)
    else:
        return [_create_tool_message(agent_action, observation)]


@deprecated
def _format_to_tool_messages(
    intermediate_steps: Sequence[Tuple[AgentAction, MCPToolInvocationResponse | str]],
) -> List[BaseMessage]:
    """Convert (AgentAction, tool output) tuples into ToolMessages.

    Args:
        intermediate_steps: Steps the LLM has taken to date, along with observations.

    Returns:
        list of messages to send to the LLM for the next prediction.

    """

    messages = []
    for agent_action, observation in intermediate_steps:
        if isinstance(agent_action, ToolAgentAction):
            new_messages = list(agent_action.message_log) + _create_tool_message_int(agent_action, observation)
            messages.extend([new for new in new_messages if new not in messages])
        else:
            messages.append(AIMessage(content=agent_action.log))
    return messages
