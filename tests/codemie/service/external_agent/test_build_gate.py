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

from unittest.mock import MagicMock, patch

import pytest

from codemie.core.models import AssistantChatRequest
from codemie.rest_api.a2a.server.codemie_task_manager import CodemieTaskManager
from codemie.rest_api.a2a.types import (
    Message,
    Part,
    Role,
    SendMessageRequest,
    SendMessageRPCRequest,
    Task,
    TaskState,
)
from codemie.rest_api.models.assistant import Assistant, AssistantType
from codemie.rest_api.security.user import User
from codemie.service.assistant.assistant_health_check_service import AssistantHealthCheckService
from codemie.service.assistant.subagent_build import BuildChannel
from codemie.service.assistant_service import AssistantService
from codemie.service.external_agent.kinds import ExternalAgentRefused, RunPath
from tests.codemie.service.external_agent.conftest import TEST_KIND_REASON

POLICY = "codemie.service.assistant_service.resolve_build_policy"


class GatePassed(Exception):
    """Raised by the patched policy resolver: the build got past the gate."""


def _assistant(type_value):
    assistant = MagicMock(spec=Assistant)
    assistant.id = "assistant-1"
    assistant.name = "ext"
    assistant.type = type_value
    assistant.context = []
    assistant.toolkits = []
    assistant.llm_model_type = None
    return assistant


def _user():
    user = MagicMock(spec=User)
    user.id = "user-1"
    user.name = "tester"
    return user


def _build(assistant, **kwargs):
    return AssistantService.build_agent_handle(
        assistant=assistant, request=AssistantChatRequest(text="hi"), user=_user(), request_uuid="u-1", **kwargs
    )


@pytest.fixture
def stop_after_gate():
    with (
        patch.object(AssistantService, "_apply_conversation_runtime_overrides", return_value=None),
        patch(POLICY, side_effect=GatePassed),
    ):
        yield


@pytest.mark.parametrize(
    "kwargs",
    [
        {"channel": BuildChannel.A2A},
        {"channel": BuildChannel.HEALTH_CHECK},
        {"channel": BuildChannel.WORKFLOW},
        {"channel": None},
        {"channel": BuildChannel.STREAM, "is_subagent": True},
    ],
)
def test_build_refuses_unsupported_path(refusing_kind, stop_after_gate, kwargs):
    kind = refusing_kind(set())
    with pytest.raises(ExternalAgentRefused) as err:
        _build(_assistant(kind.name), **kwargs)
    assert str(err.value) == TEST_KIND_REASON


@pytest.mark.parametrize(
    "channel",
    [BuildChannel.STREAM, BuildChannel.RESUME, BuildChannel.HEDGED, BuildChannel.SYNC, BuildChannel.BACKGROUND],
)
def test_build_does_not_ask_where_chat_already_asked(refusing_kind, stop_after_gate, channel):
    kind = refusing_kind(set())
    with pytest.raises(GatePassed):
        _build(_assistant(kind.name), channel=channel)


@pytest.mark.parametrize("channel", [*BuildChannel, None])
@pytest.mark.parametrize("is_subagent", [False, True])
def test_a2a_assistant_passes_gate_on_every_channel(stop_after_gate, channel, is_subagent):
    with pytest.raises(GatePassed):
        _build(_assistant(AssistantType.A2A.value), channel=channel, is_subagent=is_subagent)


def test_every_build_channel_is_mapped_or_already_asked():
    from codemie.service.external_agent.kinds import path_for_build

    mapped = {c: path_for_build(c, False) for c in BuildChannel}
    assert {c for c, p in mapped.items() if p is None} == {
        BuildChannel.STREAM,
        BuildChannel.RESUME,
        BuildChannel.HEDGED,
        BuildChannel.SYNC,
        BuildChannel.BACKGROUND,
    }
    assert mapped[BuildChannel.A2A] is RunPath.a2a_server
    assert mapped[BuildChannel.HEALTH_CHECK] is RunPath.health


def test_health_check_reports_unhealthy_with_the_reason(refusing_kind):
    kind = refusing_kind({RunPath.chat})
    assistant = _assistant(kind.name)
    request = MagicMock()
    request.version = None
    with (
        patch.object(AssistantHealthCheckService, "_validate_assistant_configuration", return_value=(True, None)),
        patch.object(AssistantHealthCheckService, "_extract_expected_tool_names", return_value=set()),
    ):
        response = AssistantHealthCheckService.health_check_assistant(assistant, request, _user())
    assert response.is_healthy is False
    assert TEST_KIND_REASON in response.error.details


@pytest.mark.asyncio
async def test_a2a_server_task_fails_with_the_reason(refusing_kind):
    kind = refusing_kind({RunPath.chat})
    tasks: dict[str, Task] = {}

    def save(self, refresh=False):
        tasks[self.id] = self
        return self

    manager = CodemieTaskManager(assistant=_assistant(kind.name), user=_user())
    message = Message(role=Role.USER, parts=[Part(text="x")])
    request = SendMessageRPCRequest(id="r-1", params=SendMessageRequest(message=message))
    with (
        patch.object(Task, "find_by_id", side_effect=tasks.get),
        patch.object(Task, "save", save),
        patch.object(Task, "update", save),
    ):
        response = await manager.on_send_task(request)
    task = response.result.task
    assert task.status.state == TaskState.FAILED
    assert task.status.message.parts[0].text == f"Error: {TEST_KIND_REASON}"
