# Copyright 2026 EPAM Systems, Inc. ("EPAM")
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

import asyncio
import contextvars
import json
from collections.abc import Callable
from concurrent.futures import Future
from typing import TYPE_CHECKING, Any, NoReturn

from fastapi import Request, status
from starlette.responses import StreamingResponse

from codemie.configs import config, logger
from codemie.core.ability import Ability, Action
from codemie.core.exceptions import ExtendedHTTPException, ValidationException
from codemie.core.thread_context import ContextExecutor
from codemie.rest_api.models.assistant import Assistant, MCPServerDetails
from codemie.rest_api.models.conversation import Conversation
from codemie.rest_api.models.skill import Skill
from codemie.rest_api.sse_adapter import finalize_stream_response
from codemie.service.assistant.mcp_secrets import find_masked_fields, masked_secrets_error, restore_masked_secrets
from codemie.service.filter.mcp_config_ids import normalize_mcp_config_ids

if TYPE_CHECKING:
    from codemie.core.models import AssistantChatRequest
    from codemie.core.thread import ThreadedGenerator
    from codemie.rest_api.security.user import User
    from codemie.workflows.workflow import WorkflowExecutor

NDJSON_MEDIA_TYPE = "application/x-ndjson"
WORKFLOW_EXECUTION_ID_KEY = "workflow_execution_id"


# Keep a general-purpose pool for unrelated background work. Workflow streaming producers,
# assistant execution, and ThoughtConsumer readers must not share a pool because they can
# block one another under load; separate pools prevent cross-role starvation.
executor = ContextExecutor(
    max_workers=config.THREAD_POOL_MAX_WORKERS,
    thread_name_prefix="default",
    keep_time=False,
)
producer_executor = ContextExecutor(
    max_workers=config.THREAD_POOL_MAX_WORKERS,
    thread_name_prefix="producer",
    keep_time=False,
)
assistant_executor = ContextExecutor(
    max_workers=config.ASSISTANT_THREAD_POOL_MAX_WORKERS,
    thread_name_prefix="assistant",
    keep_time=False,
)
consumer_executor = ContextExecutor(
    max_workers=config.THREAD_POOL_MAX_WORKERS,
    thread_name_prefix="consumer",
    keep_time=False,
)
# The assistant chat routes run their blocking handlers here, not on the event loop's default executor and not
# on assistant_executor: the setup thread builds models and hands work on to assistant_executor, so sharing
# it could starve the hand-off.
assistant_chat_executor = ContextExecutor(
    max_workers=config.ASSISTANT_CHAT_THREAD_POOL_MAX_WORKERS,
    thread_name_prefix="assistant-chat",
    keep_time=True,
)


async def run_in_assistant_chat_executor[T](fn: Callable[..., T], /, *args: Any) -> T:
    """Run a blocking assistant chat handler on assistant_chat_executor, keeping the caller's contextvars."""
    loop = asyncio.get_running_loop()
    return await loop.run_in_executor(assistant_chat_executor, fn, *args)


def raise_access_denied(action: str) -> NoReturn:
    raise ExtendedHTTPException(
        code=status.HTTP_401_UNAUTHORIZED,
        message="Access denied",
        details=f"You do not have the necessary permissions to {action} this entity.",
        help="Please ensure you have the correct role or permissions assigned to your account. "
        "If you believe this is an error, contact your system administrator.",
    )


def raise_forbidden(action: str) -> NoReturn:
    raise ExtendedHTTPException(
        code=status.HTTP_403_FORBIDDEN,
        message="Access denied",
        details=f"You do not have the necessary permissions to {action} this entity.",
        help="Please ensure you have the correct role or permissions assigned to your account. "
        "If you believe this is an error, contact your system administrator.",
    )


def raise_unprocessable_entity(action: str, resource: str, exc: Exception) -> NoReturn:
    raise ExtendedHTTPException(
        code=status.HTTP_422_UNPROCESSABLE_ENTITY,
        message=f"Failed to {action} a {resource}",
        details=f"An error occurred while trying to {action} a {resource}: {str(exc)}",
        help="Please check your request format and try again. If the issue persists, contact support.",
    ) from exc


def raise_conflict(message: str) -> NoReturn:
    raise ExtendedHTTPException(
        code=status.HTTP_409_CONFLICT,
        message=message,
        details=message,
        help="Resolve the conflict and retry.",
    )


def raise_not_found(resource_id: str, resource_type: str) -> NoReturn:
    raise ExtendedHTTPException(
        code=status.HTTP_404_NOT_FOUND,
        message=f"{resource_type} not found",
        details=f"The {resource_type} with ID [{resource_id}] could not be found in the system.",
        help="Please ensure the specified ID is correct",
    )


def raise_assistant_not_found(assistant_id: str) -> NoReturn:
    raise ExtendedHTTPException(
        code=status.HTTP_404_NOT_FOUND,
        message="Assistant not found",
        details=f"No assistant found with the id '{assistant_id}'.",
        help="Please check the assistant id and ensure it is correct. ",
    )


def raise_assistant_view_denied() -> NoReturn:
    raise_access_denied("view")


def get_assistant_by_id_or_raise(assistant_id: str) -> Assistant:
    """
    Retrieves an assistant by ID or raises a standardized exception if not found
    """
    assistant = Assistant.find_by_id(assistant_id)
    if not assistant:
        raise_assistant_not_found(assistant_id)
    return assistant


def own_conversation_for_write(conversation_id: str, user: User) -> tuple[Conversation | None, bool]:
    """The ownership rule of a turn in a conversation (``/send`` and the legacy routes' turn admission): the
    conversation's owner reference (``find_owner_ref``, no history) when ``user`` owns it, else ``None`` (missing or
    foreign); and whether ``user`` may WRITE it."""
    conversation = Conversation.find_owner_ref(conversation_id)
    if conversation is None or not conversation.is_owned_by(user):
        return None, False
    return conversation, Ability(user).can(Action.WRITE, conversation)


def check_user_can_access_assistant(user: User, assistant: Assistant, action_name: str, action_type: Action) -> None:
    """
    Checks if a user has permission to perform an action on an assistant
    """
    # A named grant (READ only) is read by Ability itself when no other role admits the user.
    if not Ability(user).can(action_type, assistant):
        raise_access_denied(action_name)


def get_skill_by_id_or_raise(skill_id: str) -> Skill:
    """
    Retrieves a skill by ID or raises a standardized exception if not found
    """
    skill = Skill.find_by_id(skill_id)
    if not skill:
        raise ExtendedHTTPException(
            code=status.HTTP_404_NOT_FOUND,
            message="Skill not found",
            details=f"No skill found with the id '{skill_id}'.",
            help="Please check the skill id and ensure it is correct. ",
        )
    return skill


def check_user_can_access_skill(user: User, skill: Skill, action_type: Action) -> None:
    """
    Checks if a user has permission to perform an action on a skill
    """
    if not Ability(user).can(action_type, skill):
        raise_forbidden(action_type.value)


def _mcp_owner_with_write_access(assistant_id: str | None, skill_id: str | None, user: User) -> Assistant | Skill:
    if skill_id:
        skill = get_skill_by_id_or_raise(skill_id)
        check_user_can_access_skill(user, skill, Action.WRITE)
        return skill

    assistant = get_assistant_by_id_or_raise(assistant_id)
    check_user_can_access_assistant(user, assistant, "update", Action.WRITE)
    return assistant


def resolve_mcp_server_for_call(
    mcp_server: MCPServerDetails, assistant_id: str | None, user: User, skill_id: str | None = None
) -> MCPServerDetails:
    """
    Returns the MCP server to contact for a test or tools-list call, with masked secrets restored from the
    stored server of the assistant or skill that owns it. The result is a copy for the call only; nothing is
    persisted.
    """
    if assistant_id and skill_id:
        raise ExtendedHTTPException(
            code=status.HTTP_400_BAD_REQUEST,
            message="Specify either assistant_id or skill_id, not both",
            details="The MCP server can be resolved against one stored assistant or one stored skill.",
            help="Send only the id of the entity that owns the MCP server.",
        )

    if not assistant_id and not skill_id:
        offenders = find_masked_fields([mcp_server])
        if offenders:
            raise masked_secrets_error(offenders)
        return mcp_server

    owner = _mcp_owner_with_write_access(assistant_id, skill_id, user)
    return restore_masked_secrets([mcp_server], owner.mcp_servers)[0]


def validate_run_attributes_and_raise(request: AssistantChatRequest, user: User) -> None:
    """
    Rejects attempts to change the run attributes of a conversation that already has history.
    """
    if not request.attributes or not request.save_history or not request.conversation_id:
        return

    conversation = Conversation.find_by_id(request.conversation_id)
    if not conversation:
        return

    if not Ability(user).can(Action.READ, conversation):
        request.attributes = None
        return

    if conversation.history and request.attributes != conversation.attributes:
        raise ExtendedHTTPException(
            code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            message="Run attributes cannot be changed",
            details="Attributes are set when the conversation starts and are immutable afterwards.",
            help="Omit attributes or send the same attributes the conversation was started with, "
            "or start a new conversation.",
        )


def run_in_thread_pool(func, *args):
    future = executor.submit(func, *args)
    return future


def run_producer_in_thread_pool(func, *args):
    future = producer_executor.submit(func, *args)
    return future


def run_assistant_in_thread_pool(func, *args, context: contextvars.Context | None = None):
    if context is None:
        return assistant_executor.submit(func, *args)
    return context.run(assistant_executor.submit, func, *args)


def _log_consumer_exception(future: Future) -> None:
    exc = future.exception()
    if exc is not None:
        logger.error("ThoughtConsumer: consumer thread failed with an unhandled exception", exc_info=exc)


def run_consumer_in_thread_pool(func, *args):
    future = consumer_executor.submit(func, *args)
    future.add_done_callback(_log_consumer_exception)
    return future


def remove_nulls(obj):
    if isinstance(obj, dict):
        return {k: remove_nulls(v) for k, v in obj.items() if v is not None}

    elif isinstance(obj, list):
        return [remove_nulls(i) for i in obj if i is not None]

    return obj


def _handle_streaming_execution(
    workflow: "WorkflowExecutor",
    raw_request: Request,
    generator_queue: ThreadedGenerator,
    execution_id: str,
    negotiated: bool = False,
) -> StreamingResponse:
    """
    Handle synchronous streaming workflow execution.

    Args:
        workflow: WorkflowExecutor already initialized with the generator_queue
        raw_request: FastAPI request for disconnect handling
        generator_queue: ThreadedGenerator that was passed during workflow creation
        execution_id: Workflow execution ID injected into every streamed chunk
        negotiated: True to serve Server-Sent Events instead of NDJSON

    Returns:
        StreamingResponse with NDJSON content, or SSE content when negotiated
    """
    raw_request.state.on_disconnect(lambda: _handle_client_disconnect(generator_queue))

    wrapped_stream = _serve_workflow_stream(workflow, generator_queue, execution_id)

    headers = {
        "Cache-Control": "no-cache",
        "X-Accel-Buffering": "no",
    }

    response = StreamingResponse(
        content=wrapped_stream,
        media_type=NDJSON_MEDIA_TYPE,
        headers=headers,
    )
    # Workflow streams are not hidden today (hide=False).
    return finalize_stream_response(response, negotiated, hide=False)


def _handle_client_disconnect(threaded_generator: ThreadedGenerator):
    """Stop thread generator queue on client disconnect"""
    if not threaded_generator.is_closed():
        logger.debug("Workflow streaming client disconnected")
        threaded_generator.close()


def _serve_workflow_stream(workflow: "WorkflowExecutor", generator_queue: ThreadedGenerator, execution_id: str):
    """
    Execute workflow in thread and yield streaming data.

    The workflow is already initialized with the generator_queue, so no mutation is needed.

    Args:
        workflow: WorkflowExecutor with generator_queue already set
        generator_queue: ThreadedGenerator to read messages from
        execution_id: Injected into every chunk as workflow_execution_id
    """
    from codemie.chains.base import StreamedGenerationResult
    from time import time
    from types import SimpleNamespace

    execution_start = time()

    run_producer_in_thread_pool(workflow.stream_to_client)

    generation_result = None
    accumulated_content = ""
    while True:
        value = generator_queue.queue.get()
        if value is not StopIteration:
            generation_result = json.loads(value, object_hook=lambda d: SimpleNamespace(**d))
            accumulated_content += getattr(generation_result, 'generated_chunk', '') or ''

            chunk = json.loads(value)
            chunk[WORKFLOW_EXECUTION_ID_KEY] = execution_id
            yield f"{json.dumps(chunk)}\n"
            generator_queue.queue.task_done()
        else:
            # Skip if the last chunk already carries last=True (e.g. state_interrupted).
            if getattr(generation_result, 'last', False):
                break

            # Always send the final chunk so clients can reliably detect stream completion.
            # We intentionally avoid querying the DB here: when delete_on_completion=True,
            # the execution record may already be deleted by _auto_delete_execution() which
            # races with this consumer after thought_queue.close() signals StopIteration.
            # The generated text comes from accumulated stream chunks; thought.message is the
            # fallback for thought-only nodes that emit no generated_chunk deltas.
            thought = getattr(generation_result, 'thought', None)
            final_message = StreamedGenerationResult(
                generated=accumulated_content or (thought.message if thought else ""),
                time_elapsed=time() - execution_start,
                generated_chunk="",
                last=True,
                workflow_execution_id=execution_id,
            )
            yield f"{final_message.model_dump_json()}\n"
            break


def normalize_mcp_config_ids_or_400(value) -> list[str] | None:
    """Normalise the ``mcp_config_ids`` list filter; a bad shape or too many ids is a 400."""
    try:
        return normalize_mcp_config_ids(value)
    except ValidationException as exc:
        raise ExtendedHTTPException(
            code=status.HTTP_400_BAD_REQUEST,
            message="Invalid mcp_config_ids format",
            details="mcp_config_ids must be a list of strings",
            help="Check the mcp_config_ids filter format",
        ) from exc
