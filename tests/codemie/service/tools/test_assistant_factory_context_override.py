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

from unittest.mock import Mock, patch

from codemie.core.models import AssistantChatRequest
from codemie.rest_api.models.assistant import Assistant
from codemie.rest_api.security.user import User
from codemie.service.tools.assistant_factory import AssistantFactory


@patch("codemie.service.assistant_service.AssistantService.build_agent_handle")
def test_sub_assistant_request_ignores_context_override(mock_build_agent_handle):
    """AC9: the orchestrator's datasource override must not reach its sub-assistants."""
    sub_assistant = Mock(spec=Assistant)
    sub_assistant.id = "sub"
    sub_assistant.project = None
    request = AssistantChatRequest(text="hi", context_override=["x"])

    AssistantFactory(
        assistant=sub_assistant, user=Mock(spec=User), request=request, request_uuid="u", thread_generator=None
    ).build()

    sub_request = mock_build_agent_handle.call_args.kwargs["request"]
    assert sub_request.context_override is None
    assert sub_request.text == "hi"
    assert request.context_override == ["x"]


@patch("codemie.service.assistant_service.AssistantService.build_agent_handle")
def test_builtin_clone_keeps_context_override(mock_build_agent_handle):
    """A builtin subagent clone is the parent assistant, so it searches the datasources the user selected."""
    builtin_clone = Mock(spec=Assistant)
    builtin_clone.id = None
    builtin_clone.project = None
    builtin_clone._runtime_builtin_subagent = Mock()
    request = AssistantChatRequest(text="hi", context_override=["picked-id"])

    AssistantFactory(
        assistant=builtin_clone, user=Mock(spec=User), request=request, request_uuid="u", thread_generator=None
    ).build()

    clone_request = mock_build_agent_handle.call_args.kwargs["request"]
    assert clone_request.context_override == ["picked-id"]
    assert clone_request is request
