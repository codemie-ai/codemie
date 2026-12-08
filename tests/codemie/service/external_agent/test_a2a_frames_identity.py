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

"""Byte-identity of the A2A handler's stream frames: goldens captured from the handler before it used the builders."""

import asyncio
import uuid
from unittest.mock import MagicMock, patch

import pytest

from codemie.rest_api.a2a.types import (
    AgentCapabilities,
    AgentCard,
    AgentInterface,
    Artifact,
    Message,
    Part,
    Role,
    TaskArtifactUpdateEvent,
    TaskState,
    TaskStatus,
    TaskStatusUpdateEvent,
)
from codemie.rest_api.handlers.assistant_handlers import A2AAssistantHandler
from codemie.rest_api.models.assistant import AssistantChatRequest

FIXED_UUID = uuid.UUID("00000000-0000-4000-8000-000000000001")
NOW = 100.0
START = 90.0

STATUS_GOLDEN = '{"time_elapsed":null,"generated_chunk":null,"generated":null,"thought":{"id":"00000000-0000-4000-8000-000000000001","parent_id":null,"metadata":{},"in_progress":true,"event_type":null,"input_text":"","message":"thinking","author_type":"Agent","author_name":"Remote","output_format":"text","error":false,"interrupted":false,"aborted":false,"truncated":false,"children":[],"routing":null},"context":null,"last":false,"debug":null,"workflow_execution_id":null,"workflow_state":null,"execution_error":null,"success":null,"agent_error":null,"tool_errors":null,"error_details":null,"a2ui":null,"tool_call_pending":null,"money_spent":null,"routing":null}'
SUBMITTED_GOLDEN = '{"time_elapsed":null,"generated_chunk":null,"generated":null,"thought":{"id":"00000000-0000-4000-8000-000000000001","parent_id":null,"metadata":{},"in_progress":true,"event_type":null,"input_text":"hello","message":"","author_type":"Agent","author_name":"Remote","output_format":"text","error":false,"interrupted":false,"aborted":false,"truncated":false,"children":[],"routing":null},"context":null,"last":false,"debug":null,"workflow_execution_id":null,"workflow_state":null,"execution_error":null,"success":null,"agent_error":null,"tool_errors":null,"error_details":null,"a2ui":null,"tool_call_pending":null,"money_spent":null,"routing":null}'
ANSWER_GOLDEN = '{"time_elapsed":10.0,"generated_chunk":"a b","generated":null,"thought":null,"context":null,"last":false,"debug":null,"workflow_execution_id":null,"workflow_state":null,"execution_error":null,"success":null,"agent_error":null,"tool_errors":null,"error_details":null,"a2ui":null,"tool_call_pending":null,"money_spent":null,"routing":null}'
SEPARATE_ANSWER_GOLDEN = '{"time_elapsed":10.0,"generated_chunk":"\\n\\na b","generated":null,"thought":null,"context":null,"last":false,"debug":null,"workflow_execution_id":null,"workflow_state":null,"execution_error":null,"success":null,"agent_error":null,"tool_errors":null,"error_details":null,"a2ui":null,"tool_call_pending":null,"money_spent":null,"routing":null}'
ERROR_GOLDEN = '{"time_elapsed":10.0,"generated_chunk":"","generated":"Error: boom","thought":null,"context":null,"last":true,"debug":null,"workflow_execution_id":null,"workflow_state":null,"execution_error":null,"success":null,"agent_error":null,"tool_errors":null,"error_details":null,"a2ui":null,"tool_call_pending":null,"money_spent":null,"routing":null}'
FINAL_GOLDEN = '{"time_elapsed":10.0,"generated_chunk":"","generated":"xy","thought":null,"context":null,"last":true,"debug":null,"workflow_execution_id":null,"workflow_state":null,"execution_error":null,"success":null,"agent_error":null,"tool_errors":null,"error_details":null,"a2ui":null,"tool_call_pending":null,"money_spent":null,"routing":null}'
INPUT_REQUIRED_STREAM_GOLDEN = [
    '{"time_elapsed":null,"generated_chunk":null,"generated":null,"thought":{"id":"00000000-0000-4000-8000-000000000001","parent_id":null,"metadata":{},"in_progress":true,"event_type":null,"input_text":"","message":"Which city?","author_type":"Agent","author_name":"Remote","output_format":"text","error":false,"interrupted":false,"aborted":false,"truncated":false,"children":[],"routing":null},"context":null,"last":false,"debug":null,"workflow_execution_id":null,"workflow_state":null,"execution_error":null,"success":null,"agent_error":null,"tool_errors":null,"error_details":null,"a2ui":null,"tool_call_pending":null,"money_spent":null,"routing":null}',
    '{"time_elapsed":0.0,"generated_chunk":"","generated":"Which city?","thought":null,"context":null,"last":true,"debug":null,"workflow_execution_id":null,"workflow_state":null,"execution_error":null,"success":null,"agent_error":null,"tool_errors":null,"error_details":null,"a2ui":null,"tool_call_pending":null,"money_spent":null,"routing":null}',
]


@pytest.fixture(autouse=True)
def frozen():
    with (
        patch("uuid.uuid4", return_value=FIXED_UUID),
        patch("codemie.rest_api.handlers.assistant_handlers.time", return_value=NOW),
    ):
        yield


def _handler() -> A2AAssistantHandler:
    assistant = MagicMock()
    assistant.agent_card = AgentCard(
        name="Remote",
        description="d",
        version="1.0.0",
        capabilities=AgentCapabilities(streaming=True),
        skills=[],
        supportedInterfaces=[AgentInterface(url="https://remote.example.com/rpc", protocolBinding="JSONRPC")],
    )
    user = MagicMock()
    user.id = "user-1"
    with patch("codemie.rest_api.handlers.assistant_handlers.RemoteAgentConnections"):
        return A2AAssistantHandler(assistant=assistant, user=user, request_uuid="u")


def _status(state, text=None):
    message = Message(role=Role.AGENT, parts=[Part(text=text)]) if text else None
    return TaskStatusUpdateEvent(taskId="t", contextId="c", status=TaskStatus(state=state, message=message))


def _artifact():
    return TaskArtifactUpdateEvent(taskId="t", contextId="c", artifact=Artifact(parts=[Part(text="a"), Part(text="b")]))


def test_status_update_thought_is_byte_identical():
    frame = _handler()._format_stream_update(_status(TaskState.WORKING, "thinking"), START)

    assert frame.model_dump_json() == STATUS_GOLDEN


def test_submitted_status_thought_is_byte_identical():
    frame = _handler()._format_stream_update(_status(TaskState.SUBMITTED, "hello"), START)

    assert frame.model_dump_json() == SUBMITTED_GOLDEN


def test_artifact_answer_chunk_is_byte_identical():
    handler = _handler()

    assert handler._format_stream_update(_artifact(), START).model_dump_json() == ANSWER_GOLDEN
    assert handler._format_stream_update(_artifact(), START, True).model_dump_json() == SEPARATE_ANSWER_GOLDEN


def test_stream_error_frame_is_byte_identical():
    generator_queue = MagicMock()

    A2AAssistantHandler._send_stream_error(generator_queue, ValueError("boom"), START)

    assert generator_queue.send.call_args[0][0] == ERROR_GOLDEN


def test_finish_stream_final_frame_is_byte_identical():
    handler = _handler()
    generator_queue = MagicMock()
    generator_queue.thoughts = []

    with patch.object(handler, "save_chat_history"):
        final_chunk = handler._finish_stream(
            generator_queue, AssistantChatRequest(text="x"), START, None, ["x", "y"], False
        )

    assert final_chunk == FINAL_GOLDEN


def test_input_required_final_thought_workaround_is_byte_identical():
    handler = _handler()

    async def send_task(params, callback):
        callback(_status(TaskState.WORKING), handler.agent_card)
        callback(_status(TaskState.INPUT_REQUIRED, "Which city?"), handler.agent_card)

    handler.remote_connection.send_task = send_task
    chunks = []

    async def drain(body_iterator):
        async for chunk in body_iterator:
            chunks.append(chunk)

    with patch.object(handler, "save_chat_history"):
        response = handler._handle_a2a_stream(AssistantChatRequest(text="run", stream=True), MagicMock())
        asyncio.run(drain(response.body_iterator))

    assert chunks == INPUT_REQUIRED_STREAM_GOLDEN
