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

from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from codemie.core.exceptions import ExtendedHTTPException
from codemie.core.models import AssistantChatRequest
from codemie.rest_api.handlers.assistant_handlers import StandardAssistantHandler, get_request_handler
from codemie.rest_api.routers.assistant._ask import _ask_assistant
from codemie.rest_api.security.user import User
from codemie.rest_api.models.assistant import Assistant
from codemie.service.assistant_service import AssistantService
from codemie.service.external_agent.kinds import ExternalAgentRefused, RunPath
from codemie.service.request_summary_manager import request_summary_manager
from tests.codemie.service.external_agent.conftest import TEST_KIND_REASON

ASK = "codemie.rest_api.routers.assistant._ask"


@pytest.fixture
def user():
    return User(id="user-1", username="tester", name="Tester")


def _assistant(kind):
    assistant = MagicMock(spec=Assistant)
    assistant.id = None
    assistant.project = "p"
    assistant.type = kind.name
    assistant.hedging_config = None
    return assistant


def _ask(assistant, user):
    raw_request = MagicMock()
    raw_request.state.uuid = "chat-gate-uuid"
    request = AssistantChatRequest(text="hi", workflow_execution_id=None, version=None, sub_assistants_versions={})
    return _ask_assistant(assistant, raw_request, request, user, MagicMock())


@pytest.fixture
def ask_env():
    with (
        patch(f"{ASK}.check_user_can_access_assistant"),
        patch(f"{ASK}.assistant_user_interaction_service.record_usage") as record_usage,
        patch.object(StandardAssistantHandler, "save_chat_history") as save,
    ):
        yield SimpleNamespace(save=save, record_usage=record_usage)


def test_a_refused_chat_answers_400_with_the_reason(refusing_kind, user, ask_env):
    kind = refusing_kind({RunPath.evaluate})

    with pytest.raises(ExtendedHTTPException) as caught:
        _ask(_assistant(kind), user)

    assert caught.value.code == 400
    assert caught.value.details == {"reason": TEST_KIND_REASON}


def test_a_refused_chat_saves_its_error_turn_and_leaves_no_request_summary(refusing_kind, user, ask_env):
    kind = refusing_kind({RunPath.evaluate})
    before = len(request_summary_manager.request_summaries)

    for _ in range(3):
        with pytest.raises(ExtendedHTTPException):
            _ask(_assistant(kind), user)

    assert len(request_summary_manager.request_summaries) == before
    assert ask_env.save.call_count == 3
    assert TEST_KIND_REASON in ask_env.save.call_args.args[0].response


def test_a_refused_chat_records_no_assistant_usage(refusing_kind, user, ask_env):
    kind = refusing_kind({RunPath.evaluate})

    with pytest.raises(ExtendedHTTPException):
        _ask(_assistant(kind), user)

    ask_env.record_usage.assert_not_called()


def test_save_error_resolves_the_handler_without_asking_for_a_path(refusing_kind, user):
    kind = refusing_kind({RunPath.evaluate})

    handler = get_request_handler(_assistant(kind), user, "uuid", path=None)

    assert isinstance(handler, StandardAssistantHandler)


def test_the_default_path_is_chat(refusing_kind, user):
    kind = refusing_kind({RunPath.chat})

    assert isinstance(get_request_handler(_assistant(kind), user, "uuid"), StandardAssistantHandler)


def test_the_evaluate_path_is_refused_when_the_kind_does_not_run_there(refusing_kind, user):
    kind = refusing_kind({RunPath.chat})

    with pytest.raises(ExternalAgentRefused):
        get_request_handler(_assistant(kind), user, "uuid", path=RunPath.evaluate)


def _resume_handler(kind, user):
    handler = get_request_handler(_assistant(kind), user, "uuid", path=None)
    return handler


def test_resume_of_a_refused_kind_without_access_gets_the_access_error(refusing_kind, user):
    handler = _resume_handler(refusing_kind({RunPath.evaluate}), user)
    denied = ExtendedHTTPException(code=403, message="denied")

    with patch.object(handler, "_authorize_tool_call_resume", side_effect=denied):
        with pytest.raises(ExtendedHTTPException) as caught:
            handler.resume_tool_call(MagicMock(), MagicMock())

    assert caught.value is denied


def test_a_refused_chat_builds_no_agent(refusing_kind, user, ask_env):
    kind = refusing_kind(set())

    with patch.object(AssistantService, "build_agent_handle") as build, pytest.raises(ExtendedHTTPException) as caught:
        _ask(_assistant(kind), user)

    assert caught.value.code == 400
    assert caught.value.details == {"reason": TEST_KIND_REASON}
    build.assert_not_called()
