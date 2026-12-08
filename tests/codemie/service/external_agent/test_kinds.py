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
from unittest.mock import MagicMock

import pytest

from codemie.rest_api.models.assistant import AssistantType
from codemie.service.assistant.subagent_build import BuildChannel
from codemie.service.external_agent.kinds import (
    ExternalAgentKind,
    ExternalAgentRefused,
    RunPath,
    ensure_publishable,
    ensure_runs,
    kind_of,
    path_for_build,
    register,
)

ALL_PATHS = list(RunPath)


@pytest.mark.parametrize("path", ALL_PATHS)
def test_unregistered_type_runs_everywhere(path):
    ensure_runs(SimpleNamespace(type=AssistantType.CODEMIE), path)


@pytest.mark.parametrize("path", ALL_PATHS)
def test_a2a_runs_on_every_path(path):
    assistant = SimpleNamespace(type=AssistantType.A2A)
    assert kind_of(assistant) is not None
    ensure_runs(assistant, path)


@pytest.fixture
def session_only_kind(kind_registry):
    """A registered kind that runs on no path and is not publishable, as a product with its own session API does."""
    register(
        ExternalAgentKind(
            name="test_session_only",
            runs_on=frozenset(),
            reason="test_use_session_api",
            publish_refusal="test_not_publishable",
        )
    )
    return kind_registry["test_session_only"]


@pytest.mark.parametrize("path", ALL_PATHS)
def test_a_kind_that_runs_nowhere_is_refused_on_every_path(session_only_kind, path):
    assistant = SimpleNamespace(type=session_only_kind.name, id="a-1")

    with pytest.raises(ExternalAgentRefused) as exc_info:
        ensure_runs(assistant, path)

    assert exc_info.value.code == 400
    assert exc_info.value.details == {"reason": "test_use_session_api"}


def test_a_kind_with_a_publish_refusal_is_not_publishable(session_only_kind):
    assistant = SimpleNamespace(type=session_only_kind.name, id="a-1")

    with pytest.raises(ExternalAgentRefused) as exc_info:
        ensure_publishable(assistant)

    assert exc_info.value.code == 400
    assert exc_info.value.details == {"reason": "test_not_publishable", "assistant_id": "a-1"}


@pytest.mark.parametrize("assistant_type", [AssistantType.A2A, AssistantType.CODEMIE])
def test_a2a_and_codemie_are_publishable(assistant_type):
    ensure_publishable(SimpleNamespace(type=assistant_type, id="a-1"))


def test_kind_of_accepts_plain_string_type():
    assert kind_of(SimpleNamespace(type="A2A")).name == "A2A"
    assert kind_of(SimpleNamespace(type="codemie")) is None


def test_magicmock_assistant_has_no_kind():
    assert kind_of(MagicMock()) is None
    ensure_runs(MagicMock(), RunPath.chat)


def test_refusing_kind_raises_400_with_reason(refusing_kind):
    kind = refusing_kind({RunPath.chat})
    assistant = SimpleNamespace(type=kind.name)

    ensure_runs(assistant, RunPath.chat)
    with pytest.raises(ExternalAgentRefused) as exc_info:
        ensure_runs(assistant, RunPath.workflow)

    exc = exc_info.value
    assert exc.code == 400
    assert exc.message == kind.reason
    assert exc.details == {"reason": kind.reason}
    assert kind.reason in str(exc)


EXPECTED_PATH_FOR_BUILD = {
    BuildChannel.STREAM: None,
    BuildChannel.RESUME: None,
    BuildChannel.HEDGED: None,
    BuildChannel.SYNC: None,
    BuildChannel.BACKGROUND: None,
    BuildChannel.WORKFLOW: RunPath.workflow,
    BuildChannel.A2A: RunPath.a2a_server,
    BuildChannel.HEALTH_CHECK: RunPath.health,
}


def test_every_build_channel_is_mapped_explicitly():
    assert set(EXPECTED_PATH_FOR_BUILD) == set(BuildChannel)


@pytest.mark.parametrize("channel", list(BuildChannel))
def test_path_for_build_per_channel(channel):
    assert path_for_build(channel, is_subagent=False) is EXPECTED_PATH_FOR_BUILD[channel]


@pytest.mark.parametrize("channel", [*BuildChannel, None])
def test_subagent_wins_over_channel(channel):
    assert path_for_build(channel, is_subagent=True) is RunPath.subagent


def test_no_channel_means_chat():
    assert path_for_build(None, is_subagent=False) is RunPath.chat
