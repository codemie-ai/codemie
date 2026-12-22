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

import asyncio
from functools import partial
from typing import Optional


from fastapi import APIRouter, status, Request, Depends, BackgroundTasks, Query
from starlette.responses import StreamingResponse

from codemie.configs import logger
from codemie.core.ability import Ability, Action
from codemie.core.errors import ErrorDetailLevel
from codemie.core.models import (
    BaseModelResponse,
    AssistantChatRequest,
    AssistantEvaluationRequest,
    EvaluationResponse,
)
from codemie.service.assistant_evaluation_service import AssistantEvaluationService
from codemie.rest_api.models.assistant import (
    Assistant,
    VirtualAssistantChatRequest,
    ToolCallResumeRequest,
)
from codemie.rest_api.models.conversation import (
    ConversationMetrics,
    ConversationMetricsOut,
    SettledMoney,
)
from codemie.rest_api.routers.assistant._ask import (
    _ask_assistant,
    _ask_virtual_assistant,
    _effective_hide_tool_outputs,
    _record_hide_decision,
    _prepare_assistant_for_execution,
)
from codemie.rest_api.routers.assistant._shared import (
    _get_assistant_by_slug_or_raise,
)
from codemie.rest_api.routers.assistant._model_selection import validate_model_selection
from codemie.rest_api.routers.utils import (
    check_user_can_access_assistant,
    get_assistant_by_id_or_raise,
    own_conversation_for_write,
    raise_access_denied,
    run_in_assistant_chat_executor,
)
from codemie.rest_api.security.authentication import authenticate
from codemie.rest_api.security.user import User
from codemie.service.assistant_service import AssistantService
from codemie.service.conversation_checkpoint_service import ConsumedPause, ConversationCheckpointService
from codemie.service.conversation import assistant_turns
from codemie.service.conversation.assistant_turns import StartGeneration
from codemie.service.conversation_service import ConversationService
from codemie.rest_api.sse_adapter import finalize_stream_response, negotiate
from codemie.service.external_agent.kinds import RunPath, ensure_runs
from codemie.service.assistant.mcp_secrets import find_masked_fields, masked_secrets_error
from codemie.service.mcp.access_control import MCPAccessControlService
from codemie.service.llm_service.llm_service import llm_service
from codemie.service.spend.origin_context import spend_origin
from codemie.service.spend.traffic_class import TrafficOrigin


router = APIRouter()


@router.post(
    '/assistants/virtual/model',
    status_code=status.HTTP_200_OK,
    response_model=BaseModelResponse,
    response_model_by_alias=True,
)
async def ask_virtual_assistant(
    raw_request: Request,
    background_tasks: BackgroundTasks,
    request: VirtualAssistantChatRequest,
    user: User = Depends(authenticate),
    include_tool_errors: bool = Query(
        False,
        description='Include tool error details in response',
    ),
    error_detail_level: ErrorDetailLevel = Query(
        ErrorDetailLevel.STANDARD,
        description='Error verbosity level: minimal (code+message), standard (+http_status), full (+all details)',
    ),
) -> StreamingResponse | BaseModelResponse:
    """
    Run inference using an inline assistant definition without a database record.
    The assistant configuration is provided entirely in the request body.
    Conversation history is never persisted.
    """
    asyncio.create_task(raw_request.state.wait_for_disconnect())

    mcp_servers = MCPAccessControlService.sanitize_for_save(request.mcp_servers)
    if masked_fields := find_masked_fields(mcp_servers):
        raise masked_secrets_error(masked_fields)
    validate_model_selection(request.llm_model_type)
    llm_model_type = request.llm_model_type or llm_service.default_llm_model

    # Built through the constructor, not `model_construct`: `mcp_servers` is a property over the ORM rows relationship,
    # which needs the instance's SQLAlchemy state (model_construct skips it and drops `mcp_servers`).
    assistant = Assistant(
        id=None,
        name='virtual',
        description='',
        project=user.current_project,
        system_prompt=request.system_prompt,
        llm_model_type=llm_model_type,
        temperature=request.temperature,
        top_p=request.top_p,
        effort=request.effort,
        tools_tokens_size_limit=request.tools_tokens_size_limit,
        toolkits=request.toolkits,
        context=request.context,
        mcp_servers=mcp_servers,
        skill_ids=request.skill_ids,
        assistant_ids=request.assistant_ids,
        enabled_builtin_subagents=request.enabled_builtin_subagents,
        agent_mode=request.agent_mode,
        plan_prompt=request.plan_prompt,
        smart_tool_selection_enabled=request.smart_tool_selection_enabled,
        prompt_variables=request.prompt_variables,
        shared=False,
        is_global=False,
        is_react=True,
        creator=user.name,
    )
    # The project above only selects credentials; the request is billed as asset-less, to the user's default
    # project, as the IDE and the CLI do (EPMCDME-16625 row 12).
    assistant._runtime_bills_as_asset_less = True

    tools_config = request.tools_config or AssistantService.prepare_tools_config_from_toolkits(assistant.toolkits)

    chat_request = AssistantChatRequest.model_construct(
        conversation_id=request.conversation_id,
        # Inline definitions have no saved model selection to restore from a conversation.
        llm_model=llm_model_type,
        text=request.text,
        content_raw=request.content_raw,
        file_names=request.file_names,
        history=request.history,
        stream=request.stream,
        stream_format=request.stream_format,
        output_schema=request.output_schema,
        tools_config=tools_config,
        metadata=request.metadata,
        top_k=request.top_k,
        disable_cache=request.disable_cache,
        mcp_server_single_usage=request.mcp_server_single_usage,
        save_history=False,  # Enforced — virtual assistants never persist history
    )

    result = await run_in_assistant_chat_executor(
        _ask_virtual_assistant,
        assistant,
        raw_request,
        chat_request,
        user,
        background_tasks,
        include_tool_errors,
        error_detail_level,
    )
    return result


@router.post(
    "/assistants/{assistant_id}/model",
    status_code=status.HTTP_200_OK,
    response_model=BaseModelResponse,
    response_model_by_alias=True,
)
async def ask_assistant_by_id(
    raw_request: Request,
    assistant_id: str,
    background_tasks: BackgroundTasks,
    request: AssistantChatRequest,
    user: User = Depends(authenticate),
    include_tool_errors: bool = Query(
        False,
        description="Include tool error details in response",
    ),
    error_detail_level: ErrorDetailLevel = Query(
        ErrorDetailLevel.STANDARD,
        description="Error verbosity level: minimal (code+message), standard (+http_status), full (+all details)",
    ),
):
    """
    Ask questions for assistant by assistant id.

    Optionally specify a version number in the request body to use a specific
    historical configuration of the assistant.

    Error Handling Parameters:
    - include_tool_errors: When true, tool errors (401, 403, 5xx) are exposed separately
      from the agent's generated text, preventing the LLM from "absorbing" them.
    - error_detail_level: Controls error verbosity (minimal/standard/full)
    """
    # A request naming the caller's own conversation runs as that conversation's turn: 409 (details.reason
    # turn_running) while another turn runs there. Kept out of the docstring, which is the OpenAPI description.
    start = partial(
        ask_assistant_by_id_admitted,
        raw_request,
        assistant_id,
        background_tasks,
        request,
        user,
        include_tool_errors,
        error_detail_level,
    )
    return await _admitted(raw_request, request.conversation_id, user, start, background_tasks)


async def ask_assistant_by_id_admitted(  # noqa: PLR0913 - the route's own parameters
    raw_request: Request,
    assistant_id: str,
    background_tasks: BackgroundTasks,
    request: AssistantChatRequest,
    user: User,
    include_tool_errors=False,
    error_detail_level=ErrorDetailLevel.STANDARD,
):
    """The chat behind ``ask_assistant_by_id``, for a caller that admitted the turn itself (the conversation turn
    sender, which has claimed it); not a route."""
    asyncio.create_task(raw_request.state.wait_for_disconnect())

    # Get master assistant record
    assistant = get_assistant_by_id_or_raise(assistant_id)

    # Prepare assistant for execution (current config or specific version)
    execution_assistant = _prepare_assistant_for_execution(assistant, request, user)

    result = await run_in_assistant_chat_executor(
        _ask_assistant,
        execution_assistant,
        raw_request,
        request,
        user,
        background_tasks,
        include_tool_errors,
        error_detail_level,
        _effective_hide_tool_outputs(assistant, execution_assistant),
    )
    return result


@router.post(
    "/assistants/{assistant_id}/model/tool-call/resume",
    status_code=status.HTTP_200_OK,
    response_model=BaseModelResponse,
    response_model_by_alias=True,
)
async def resume_tool_call(
    raw_request: Request,
    assistant_id: str,
    background_tasks: BackgroundTasks,
    request: ToolCallResumeRequest,
    user: User = Depends(authenticate),
):
    """
    Resume a paused assistant conversation after a tool call confirmation.

    - action="allow": executes the pending tool call and continues the response.
    - action="deny": skips the tool call and continues the response.
    """
    return await resume_assistant_tool_call(raw_request, assistant_id, background_tasks, request, user)


async def resume_assistant_tool_call(  # noqa: PLR0913 - explicit collaborators and keyword options, no natural parameter object
    raw_request: Request,
    assistant_id: str,
    background_tasks: BackgroundTasks,
    request: ToolCallResumeRequest,
    user: User,
    *,
    recorded: bool = False,
    admitted: bool = False,
):
    """The resume behind the public route and the conversation ``/decisions`` route (not a route itself).

    ``recorded=True`` (``/decisions`` only) resumes with the decisions recorded on the pause's rows, read inside the
    consume; ``request`` then needs only ``conversation_id`` (``stream`` stays True), and its body shape is not
    checked. The authorisation, the pause's root-assistant check and the consume are the handler's (rules 4, 5).
    ``admitted=True``: the caller claimed the conversation's turn itself (the ``/decisions`` continuation); otherwise
    the resume in the caller's own conversation is admitted as its turn (409 ``turn_running`` while one runs).
    """
    start = partial(_resume_admitted, raw_request, assistant_id, background_tasks, request, user, recorded)
    if admitted:
        return await start()
    return await _admitted(raw_request, request.conversation_id, user, start, background_tasks)


async def _admitted(
    raw_request: Request,
    conversation_id: str | None,
    user: User,
    start: StartGeneration,
    background_tasks: BackgroundTasks,
):
    """Run ``start`` as the turn of the caller's own conversation under the request uuid (``assistant_turns.admit``:
    409 ``turn_running`` while a live turn runs there; a stream closed unread ends the turn, then runs
    ``background_tasks``) when the request names a conversation the caller owns and may WRITE
    (``own_conversation_for_write``, the ``/send`` rule); a missing or foreign one runs unclaimed, as before."""
    if conversation_id:
        conversation, writable = await asyncio.to_thread(own_conversation_for_write, conversation_id, user)
        if conversation is not None and writable:
            return await assistant_turns.admit(conversation_id, raw_request.state.uuid, start, background_tasks)
    return await start()


async def _resume_admitted(  # noqa: PLR0913 - explicit collaborators and keyword options, no natural parameter object
    raw_request: Request,
    assistant_id: str,
    background_tasks: BackgroundTasks,
    request: ToolCallResumeRequest,
    user: User,
    recorded: bool,
):
    """The resume once its turn is admitted."""
    asyncio.create_task(raw_request.state.wait_for_disconnect())
    assistant = get_assistant_by_id_or_raise(assistant_id)
    # Authorisation, the consume and the pinned version are the handler's (rules 4, 5).
    return await run_in_assistant_chat_executor(
        _ask_assistant_resume,
        assistant,
        raw_request,
        request,
        user,
        background_tasks,
        recorded,
    )


def _ask_assistant_resume(  # noqa: PLR0913 - explicit collaborators and keyword options, no natural parameter object
    assistant: Assistant,
    raw_request: Request,
    request: ToolCallResumeRequest,
    user: User,
    background_tasks: BackgroundTasks,
    recorded: bool = False,
):
    """
    Resume a paused turn as an ordinary streamed turn (rule 5). The handler authorises with the master, consumes the
    pause and runs it on the pinned version it restores from the pause; the route strips the stream when the master
    or that version hides tool outputs (fail-closed, as the ordinary route does).
    """
    from codemie.rest_api.handlers.assistant_handlers import get_request_handler

    # Only the conversation ``/decisions`` route (``recorded``) can retry: its decisions are rows, so a repeat of the
    # same action resumes again. The public body-driven route keeps its consume as final.
    consumed = ConsumedPause() if recorded else None
    try:
        # A resumed run builds its agent afresh on this thread, so the origin has to be published here
        # exactly as on the first turn; the agent captures it and republishes it on the pool thread.
        with spend_origin(TrafficOrigin.CONVERSATION):
            handler = get_request_handler(assistant, user, raw_request.state.uuid, path=None)
            handler.background_tasks = background_tasks
            response, version = handler.resume_tool_call(request, raw_request, recorded=recorded, consumed=consumed)
        hidden = _effective_hide_tool_outputs(assistant, version)
        _record_hide_decision(request.conversation_id, raw_request.state.uuid, hidden)
        return finalize_stream_response(
            response,
            negotiate(request.stream, request.stream_format, raw_request.headers.get("accept")),
            hidden,
        )
    except Exception:
        # Everything here runs before the first read of the stream: the hand-off to the response is that read, and a
        # failure after it is the turn's own (``begin_resume`` ends it). A ``CancelledError`` is not an ``Exception``.
        _restore_consumed_pause(consumed)
        raise


def _restore_consumed_pause(consumed: ConsumedPause | None) -> None:
    """Put the pause a failed resume startup consumed back, so the same decision can start it again. A restore that
    fails is logged and never hides the startup error the caller is about to re-raise."""
    if consumed is None or consumed.read is None:
        return
    try:
        restored = ConversationCheckpointService().restore(consumed)
    except Exception:
        logger.exception(
            f"Pause of conversation {consumed.conversation_id} could not be restored after a failed resume"
        )
        return
    logger.warning(f"Resume of conversation {consumed.conversation_id} failed to start; pause restored: {restored}")


@router.post(
    "/assistants/slug/{assistant_slug:path}/model",
    status_code=status.HTTP_200_OK,
    response_model=BaseModelResponse,
    response_model_by_alias=True,
)
def ask_assistant_by_slug(
    raw_request: Request,
    assistant_slug: str,
    background_tasks: BackgroundTasks,
    request: AssistantChatRequest,
    user: User = Depends(authenticate),
    include_tool_errors: bool = Query(
        False,
        description="Include tool error details in response",
    ),
    error_detail_level: ErrorDetailLevel = Query(
        ErrorDetailLevel.STANDARD,
        description="Error verbosity level: minimal (code+message), standard (+http_status), full (+all details)",
    ),
    project: Optional[str] = Query(
        None,
        description="Project name to scope the slug lookup. Slugs are unique per-project; "
        "pass it to resolve human-readable {project}/{slug} URLs deterministically.",
    ),
):
    """
    Ask questions for assistant by assistant slug.

    Optionally specify a version number in the request body to use a specific
    historical configuration of the assistant.

    Error Handling Parameters:
    - include_tool_errors: When true, tool errors (401, 403, 5xx) are exposed separately
    - error_detail_level: Controls error verbosity (minimal/standard/full)
    """
    # Get master assistant record
    assistant = _get_assistant_by_slug_or_raise(assistant_slug, project)

    # Prepare assistant for execution (current config or specific version)
    execution_assistant = _prepare_assistant_for_execution(assistant, request, user)

    return _ask_assistant(
        execution_assistant,
        raw_request,
        request,
        user,
        background_tasks,
        include_tool_errors,
        error_detail_level,
        _effective_hide_tool_outputs(assistant, execution_assistant),
    )


@router.post(
    "/assistants/{assistant_id}/evaluate",
    status_code=status.HTTP_200_OK,
    response_model=EvaluationResponse,
)
def evaluate_assistant(
    assistant_id: str,
    request: AssistantEvaluationRequest,
    background_tasks: BackgroundTasks,
    user: User = Depends(authenticate),
    raw_request: Request = None,
):
    """
    Evaluate an assistant against a dataset of inputs from Langfuse.
    This endpoint allows you to test an assistant's performance on a dataset asynchronously.
    The evaluation will run in the background, and results will be available in Langfuse.
    This process doesn't involve streaming and other features of the standard assistant endpoint.
    """
    # Get the assistant
    assistant = get_assistant_by_id_or_raise(assistant_id)

    # Check if user can access the assistant
    check_user_can_access_assistant(user, assistant, "view", Action.READ)
    validate_model_selection(request.llm_model)
    ensure_runs(assistant, RunPath.evaluate)
    # Use the dedicated evaluation service to process the evaluation asynchronously
    evaluation_response = AssistantEvaluationService.evaluate_assistant(
        assistant=assistant,
        dataset_id=request.dataset_id,
        experiment_name=request.experiment_name,
        llm_model=request.llm_model,
        user=user,
        request_uuid=raw_request.state.uuid,
        background_tasks=background_tasks,
        raw_request=raw_request,
        system_prompt=request.system_prompt,
    )
    logger.info(f"Evaluation task started for experiment: {request.experiment_name}")

    return evaluation_response


def _execution_usage(tokens_usage, money: SettledMoney) -> tuple[int, int, float]:
    """One execution's (input tokens, output tokens, classifier cost); its money is added to `money`."""
    if not tokens_usage:
        # No usage record at all: nothing settled here either, so the total is a subtotal.
        # `unavailable` rather than `pending`, because nothing here says a figure is coming
        # and promising one a later read cannot deliver is the worse of the two mistakes.
        money.mark_unavailable()
        return 0, 0, 0
    if tokens_usage.money_spent is None:
        money.mark_unavailable()
    else:
        # A settled subtotal that is explicitly not final still leaves the sum short.
        money.add(
            tokens_usage.money_spent,
            pending=bool(tokens_usage.money_spent_pending),
            unavailable=bool(tokens_usage.money_spent_unavailable),
        )
    classifier_cost_usd = (tokens_usage.routing.classifier_cost_usd if tokens_usage.routing else None) or 0
    return tokens_usage.input_tokens or 0, tokens_usage.output_tokens or 0, classifier_cost_usd


async def _calculate_workflow_metrics(conversation_id: str, conversation) -> ConversationMetricsOut:
    """
    Calculate metrics for workflow conversations by aggregating tokens_usage from all workflow executions.

    **A pending subtotal is settled from the ledger on the way through** (AD-28 rule 7, by the
    execution's own id - `WorkflowService.hydrate_execution_cost`), and the row keeps only what the
    ledger settled; what it could not answer for is flagged on this response alone.

    **The money total is the settled part, or nothing at all.** `tokens_usage.money_spent` is a
    truthful settled subtotal and not necessarily the whole cost of its execution: the two flags beside
    it say whether a figure is still coming (`money_spent_pending`) or is never coming
    (`money_spent_unavailable`). Collapsing a missing subtotal to `0` used to publish "this execution
    was free", and a conversation with nothing settled used to report `$0.00` as though measured, which
    AD-23 forbids: an absent figure is never a zero. `None` is returned instead, exactly as the
    assistant-conversation twin of this function - `Conversation.get_total_money_spent` - now does, and
    the response model omits the field rather than showing a number nobody measured.

    **A flagged `0.0` is one of those absences, and `money_spent is not None` cannot see it.** It is
    what `RequestSummary.calculate` writes when no run of the execution has settled yet, which on the
    LiteLLM streaming path is the normal case, and `workflow_execution_service` persists it verbatim -
    so gating the total on the figure's presence alone let that zero into the sum and published
    `$0.0000 (awaiting final cost)` where the assistant twin in the same state shows no figure at all.
    Only the flag beside the number tells a measured free execution from an unmeasured one, so the
    total is gated on the same `measured_anything` the twin computes rather than on `is None`.

    A qualified total is published as qualified, on `money_spent_pending` / `money_spent_unavailable`
    of the response - not only logged as it was while the response model had nowhere to put them.
    This is the settled sum of *persisted per-execution
    subtotals*, deliberately, and not a spend-port read: the port answers one `DimensionScope` per
    read, the conversation dimension is not emitted on workflow metric documents at all (only
    `execution_id` and `workflow_id` are), and the execution dimension would need one read per
    execution and then an addition of the figures - which is precisely the arithmetic AD-29 forbids.
    """
    from codemie.core.workflow_models import WorkflowExecution
    from codemie.service.workflow_service import WorkflowService

    # Extract unique execution_ids from conversation history
    execution_ids = {
        message.execution_id
        for message in conversation.history
        if hasattr(message, 'execution_id') and message.execution_id
    }

    # Aggregate tokens_usage from all workflow executions
    total_input_tokens = 0
    total_output_tokens = 0
    money = SettledMoney()
    total_classifier_cost_usd = 0
    total_headroom = None

    for execution_id in execution_ids:
        for execution in WorkflowExecution.get_by_execution_id(execution_id):
            tokens_usage = await WorkflowService.hydrate_execution_cost(execution)
            input_tokens, output_tokens, classifier_cost_usd = _execution_usage(tokens_usage, money)
            total_input_tokens += input_tokens
            total_output_tokens += output_tokens
            total_classifier_cost_usd += classifier_cost_usd
            headroom = tokens_usage.headroom if tokens_usage else None
            if headroom is not None:
                total_headroom = headroom if total_headroom is None else total_headroom.merged(headroom)

    # No settled subtotal means there is no total - not a zero. A genuine 0.0 (a failed call that
    # cost nothing) is a measured figure and is kept; a flagged 0.0 is not a figure at all and the
    # presence of a number cannot tell the two apart - only the flag beside it can.
    money_spent = money.total()

    logger.debug(
        f"Calculated workflow metrics for conversation {conversation_id}: "
        f"executions_count={len(execution_ids)}, "
        f"input_tokens={total_input_tokens}, output_tokens={total_output_tokens}, "
        f"money_spent={money_spent.total}, "
        f"money_spent_is_subtotal={money_spent.pending or money_spent.unavailable}"
    )

    return ConversationMetricsOut(
        conversation_id=conversation_id,
        total_input_tokens=total_input_tokens,
        total_output_tokens=total_output_tokens,
        total_money_spent=money_spent.total,
        total_classifier_cost_usd=total_classifier_cost_usd,
        # The signal this function has always computed correctly, now reaching the response instead
        # of only the debug log.
        money_spent_pending=money_spent.pending,
        money_spent_unavailable=money_spent.unavailable,
        **ConversationMetricsOut.headroom_fields(total_headroom),
    )


@router.get(
    "/assistants/metrics/{conversation_id}",
    response_model=ConversationMetricsOut,
    response_model_exclude_none=True,
)
async def conversation_metrics(conversation_id: str, user: User = Depends(authenticate)) -> ConversationMetricsOut:
    """
    Get metrics of the conversation with Assistant or Workflow

    A total still pending when it was written is settled from the ledger here (AD-28 rule 7):
    this is the read behind the chat's "Usage details", so it is where "awaiting final cost"
    turns into the figure once the ledger row has landed.

    Gated like the conversation itself: the totals are that conversation's tokens and money, and
    the read can write the settled figures back, so a caller who may not view the conversation
    gets neither.
    """
    from codemie.rest_api.models.conversation import Conversation

    conversation = Conversation.find_by_id(conversation_id)
    if conversation is not None and not Ability(user).can(Action.READ, conversation):
        raise_access_denied("view")

    # Check if this is a workflow conversation
    if conversation and conversation.is_workflow_conversation:
        return await _calculate_workflow_metrics(conversation_id, conversation)

    # For regular assistant conversations, use existing metrics from database. Only for a conversation that
    # exists: deleting one leaves its metrics row behind, and without the conversation there is nothing to
    # check the caller against - so its totals are not served at all.
    metrics = ConversationMetrics.get_by_fields({"conversation_id": conversation_id}) if conversation else None

    if not metrics:
        logger.info(f"Conversation metrics with given id {conversation_id} are not found")
        # `total_money_spent=None`, not `0`: no metrics row means nobody has priced this conversation,
        # and a zero there is a claim that it was free. The column is already `Optional[float]` because
        # a conversation with nothing settled has no figure either, so absence is representable here.
        metrics = ConversationMetrics(
            conversation_id=conversation_id, total_money_spent=None, total_output_tokens=0, total_input_tokens=0
        )
    elif conversation is not None:
        metrics = await ConversationService.hydrate_conversation_metrics(conversation, metrics)

    total_classifier_cost_usd = conversation.get_total_classifier_cost_usd() if conversation else 0

    return ConversationMetricsOut(
        conversation_id=conversation_id,
        total_input_tokens=metrics.total_input_tokens,
        total_output_tokens=metrics.total_output_tokens,
        total_money_spent=metrics.total_money_spent,
        total_classifier_cost_usd=total_classifier_cost_usd,
        money_spent_pending=metrics.money_spent_pending,
        money_spent_unavailable=metrics.money_spent_unavailable,
        **ConversationMetricsOut.headroom_fields(conversation.get_headroom_savings() if conversation else None),
    )
