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

"""Handlers store an empty-answer turn as ERROR on every save path (EPMCDME-17344)."""

from unittest.mock import Mock, patch

import pytest

from codemie.chains.base import GenerationResult, StreamedGenerationResult
from codemie.configs import config
from codemie.core.empty_answer import EMPTY_ANSWER_ERROR_CODE
from codemie.core.error_constants import ErrorCode
from codemie.core.errors import AgentErrorDetails
from codemie.core.models import AssistantChatRequest
from codemie.core.thread import CancellationReason
from codemie.rest_api.handlers.assistant_handlers import StandardAssistantHandler
from codemie.rest_api.models.base import ConversationStatus
from codemie.rest_api.security.user import User

HANDLERS = "codemie.rest_api.handlers.assistant_handlers"


@pytest.fixture
def handler():
    assistant = Mock()
    assistant.id = "assistant-123"
    assistant.project = "test-project"
    user = Mock(spec=User)
    user.id = "user-123"
    return StandardAssistantHandler(assistant=assistant, user=user, request_uuid="req-uuid")


def _empty_chunk() -> StreamedGenerationResult:
    return StreamedGenerationResult(
        generated=config.AGENT_MSG_EMPTY_ANSWER,
        last=True,
        success=False,
        execution_error=EMPTY_ANSWER_ERROR_CODE,
        agent_error=AgentErrorDetails(error_code=ErrorCode.AGENT_EMPTY_ANSWER, message=config.AGENT_MSG_EMPTY_ANSWER),
    )


def _other_failure_chunk() -> StreamedGenerationResult:
    return StreamedGenerationResult(generated="boom", last=True, success=False, execution_error="agent_timeout")


def _queue(reason=None):
    queue = Mock()
    queue.cancellation_reason = reason
    queue.thoughts = []
    return queue


def _serve_success(handler, response, reason=None):
    with patch.object(handler, "save_chat_history") as save:
        handler._handle_serve_success(0.0, AssistantChatRequest(text="q"), response, [], None, _queue(reason), Mock())
    return save.call_args.args[0]


def _drain(handler, response, reason=None):
    with (
        patch.object(handler, "save_chat_history") as save,
        patch.object(handler, "_drain_queue_items", return_value=response),
        patch("codemie.service.generation_manager.GenerationManager"),
    ):
        handler._drain_and_save_chat_history(_queue(reason), AssistantChatRequest(text="q"), 0.0, response, [])
    return save.call_args.args[0]


def _agent_returning(result):
    agent = Mock()
    agent.generate.return_value = result
    agent.get_thoughts_from_callback.return_value = []
    return agent


def _empty_generation_result() -> GenerationResult:
    return GenerationResult(
        generated=config.AGENT_MSG_EMPTY_ANSWER,
        time_elapsed=1.0,
        input_tokens_used=None,
        tokens_used=None,
        success=False,
        agent_error=AgentErrorDetails(error_code=ErrorCode.AGENT_EMPTY_ANSWER, message=config.AGENT_MSG_EMPTY_ANSWER),
    )


def _timeout_generation_result() -> GenerationResult:
    return GenerationResult(
        generated="timed out",
        time_elapsed=1.0,
        input_tokens_used=None,
        tokens_used=None,
        success=False,
        agent_error=AgentErrorDetails(error_code=ErrorCode.AGENT_TIMEOUT, message="timed out"),
    )


def _run_sync(handler, result):
    raw_request = Mock()
    raw_request.state.uuid = "req-uuid"
    with (
        patch(f"{HANDLERS}.AssistantService.build_agent", return_value=_agent_returning(result)),
        patch(f"{HANDLERS}.extract_custom_headers", return_value={}),
        patch(f"{HANDLERS}.set_disable_prompt_cache"),
        patch.object(handler, "save_chat_history") as save,
    ):
        response = handler._handle_sync(AssistantChatRequest(text="q"), raw_request, 0.0)
    return response, save.call_args.args[0]


def _run_background(handler, result):
    raw_request = Mock()
    raw_request.state.uuid = "req-uuid"
    with (
        patch(f"{HANDLERS}.AssistantService.build_agent", return_value=_agent_returning(result)),
        patch(f"{HANDLERS}.extract_custom_headers", return_value={}),
        patch(f"{HANDLERS}.set_disable_prompt_cache"),
        patch.object(handler, "save_chat_history") as save,
    ):
        handler._background_generate(AssistantChatRequest(text="q"), "task-1", raw_request, 0.0)
    return save.call_args.args[0]


class TestStreamingSave:
    def test_empty_answer_chunk_is_stored_as_error(self, handler):
        data = _serve_success(handler, _empty_chunk())

        assert data.status == ConversationStatus.ERROR
        assert data.response == config.AGENT_MSG_EMPTY_ANSWER

    def test_stopped_turn_stays_interrupted(self, handler):
        data = _serve_success(handler, _empty_chunk(), CancellationReason.ABORTED_BY_USER)

        assert data.status == ConversationStatus.INTERRUPTED

    def test_other_failure_is_still_error(self, handler):
        assert _serve_success(handler, _other_failure_chunk()).status == ConversationStatus.ERROR


class TestDrainSave:
    def test_empty_answer_chunk_is_stored_as_error(self, handler):
        data = _drain(handler, _empty_chunk())

        assert data.status == ConversationStatus.ERROR
        assert data.response == config.AGENT_MSG_EMPTY_ANSWER

    def test_stopped_turn_stays_interrupted(self, handler):
        assert _drain(handler, _empty_chunk(), CancellationReason.ABORTED_BY_USER).status == (
            ConversationStatus.INTERRUPTED
        )

    def test_other_failure_keeps_current_status(self, handler):
        assert _drain(handler, _other_failure_chunk()).status == ConversationStatus.SUCCESS

    def test_successful_turn_is_success(self, handler):
        ok = StreamedGenerationResult(generated="fine", last=True, success=True)

        assert _drain(handler, ok).status == ConversationStatus.SUCCESS


class TestBackgroundSave:
    def test_empty_answer_is_stored_as_error(self, handler):
        data = _run_background(handler, _empty_generation_result())

        assert data.status == ConversationStatus.ERROR
        assert data.response == config.AGENT_MSG_EMPTY_ANSWER

    def test_other_failure_keeps_current_status(self, handler):
        assert _run_background(handler, _timeout_generation_result()).status == ConversationStatus.SUCCESS


class TestSyncSave:
    def test_empty_answer_is_stored_as_error_and_response_reports_failure(self, handler):
        response, data = _run_sync(handler, _empty_generation_result())

        assert data.status == ConversationStatus.ERROR
        assert data.response == config.AGENT_MSG_EMPTY_ANSWER
        assert response.success is False
        assert response.generated == config.AGENT_MSG_EMPTY_ANSWER

    def test_non_empty_provider_failure_is_unchanged(self, handler):
        _, data = _run_sync(handler, _timeout_generation_result())

        assert data.status == ConversationStatus.SUCCESS
