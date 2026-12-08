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

import contextvars
import inspect
import threading
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from codemie.configs import config
from codemie.core.models import AssistantChatRequest
from codemie.rest_api.models.assistant import ToolCallResumeRequest, VirtualAssistantChatRequest
from codemie.rest_api.routers import utils
from codemie.rest_api.routers.assistant import execution
from codemie.rest_api.security.user import User

_caller_value = contextvars.ContextVar("assistant_chat_executor_test_value", default="unset")


@pytest.mark.asyncio
async def test_helper_runs_the_function_on_an_assistant_chat_thread():
    thread_name = await utils.run_in_assistant_chat_executor(lambda: threading.current_thread().name)

    assert thread_name.startswith("assistant-chat")


@pytest.mark.asyncio
async def test_helper_passes_positional_arguments_and_returns_the_result():
    result = await utils.run_in_assistant_chat_executor(lambda a, b: (a, b), 1, "two")

    assert result == (1, "two")


@pytest.mark.asyncio
async def test_helper_exposes_the_callers_context_to_the_function():
    token = _caller_value.set("from-caller")
    try:
        seen = await utils.run_in_assistant_chat_executor(_caller_value.get)
    finally:
        _caller_value.reset(token)

    assert seen == "from-caller"


def test_assistant_chat_executor_is_separate_from_the_assistant_executor():
    assert utils.assistant_chat_executor is not utils.assistant_executor
    assert utils.assistant_chat_executor._thread_name_prefix == "assistant-chat"


def _raw_request() -> MagicMock:
    async def _noop():
        return None

    raw_request = MagicMock()
    raw_request.state.wait_for_disconnect = MagicMock(return_value=_noop())
    return raw_request


def _user() -> MagicMock:
    user = MagicMock(spec=User)
    user.current_project = "demo"
    user.name = "demo-user"
    return user


@pytest.mark.asyncio
async def test_virtual_assistant_route_runs_on_the_assistant_chat_executor():
    raw_request = _raw_request()
    background_tasks = MagicMock()
    user = _user()
    # Real request values: the endpoint builds a validated Assistant ORM instance from them.
    request = VirtualAssistantChatRequest(system_prompt="p", text="hi", llm_model_type="m")

    with (
        patch.object(execution, "run_in_assistant_chat_executor", new=AsyncMock(return_value="ok")) as run,
        patch.object(execution.MCPAccessControlService, "sanitize_for_save", return_value=[]),
    ):
        result = await execution.ask_virtual_assistant(raw_request, background_tasks, request, user)

    assert result == "ok"
    args = run.call_args.args
    assert args[0] is execution._ask_virtual_assistant
    assert args[2] is raw_request
    assert args[4] is user
    assert args[5] is background_tasks
    assert run.call_args.kwargs == {}


@pytest.mark.asyncio
async def test_assistant_route_runs_on_the_assistant_chat_executor():
    raw_request = _raw_request()
    background_tasks = MagicMock()
    user = _user()
    request = AssistantChatRequest(text="hi")
    assistant = MagicMock()
    execution_assistant = MagicMock()

    with (
        patch.object(execution, "run_in_assistant_chat_executor", new=AsyncMock(return_value="ok")) as run,
        patch.object(execution, "get_assistant_by_id_or_raise", return_value=assistant),
        patch.object(execution, "_prepare_assistant_for_execution", return_value=execution_assistant),
        patch.object(execution, "_effective_hide_tool_outputs", return_value=True),
    ):
        result = await execution.ask_assistant_by_id(raw_request, "a-1", background_tasks, request, user, False, "x")

    assert result == "ok"
    assert run.call_args.args == (
        execution._ask_assistant,
        execution_assistant,
        raw_request,
        request,
        user,
        background_tasks,
        False,
        "x",
        True,
    )
    assert run.call_args.kwargs == {}


@pytest.mark.asyncio
async def test_resume_route_runs_on_the_assistant_chat_executor():
    raw_request = _raw_request()
    background_tasks = MagicMock()
    user = _user()
    request = MagicMock(spec=ToolCallResumeRequest)
    request.conversation_id = "c-1"
    assistant = MagicMock()

    with (
        patch.object(execution, "run_in_assistant_chat_executor", new=AsyncMock(return_value="ok")) as run,
        patch.object(execution, "get_assistant_by_id_or_raise", return_value=assistant),
        patch.object(execution, "own_conversation_for_write", return_value=(None, False)),  # not the caller's own
    ):
        result = await execution.resume_tool_call(raw_request, "a-1", background_tasks, request, user)

    assert result == "ok"
    assert run.call_args.args == (
        execution._ask_assistant_resume,
        assistant,
        raw_request,
        request,
        user,
        background_tasks,
        False,
    )
    assert run.call_args.kwargs == {}


def test_helper_annotates_every_parameter_and_its_result():
    signature = inspect.signature(utils.run_in_assistant_chat_executor)

    unannotated = [name for name, param in signature.parameters.items() if param.annotation is inspect.Parameter.empty]
    assert unannotated == []
    assert signature.return_annotation is not inspect.Signature.empty


def test_assistant_chat_executor_size_comes_from_its_setting():
    assert utils.assistant_chat_executor._max_workers == config.ASSISTANT_CHAT_THREAD_POOL_MAX_WORKERS
