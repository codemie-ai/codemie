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

from unittest.mock import MagicMock

import pytest

from codemie.core.models import AssistantChatRequest
from codemie.rest_api.models.assistant import Assistant
from codemie.service.external_agent.kinds import ExternalAgentRefused, RunPath
from codemie.service.tools.assistant_factory import (
    AssistantFactory,
    collect_custom_executors,
    is_fatal_custom_failure,
)

REASON = "test kind does not run on this path"


def test_refused_is_fatal_for_custom_only():
    error = ExternalAgentRefused(REASON)

    assert is_fatal_custom_failure("custom", error) is True
    assert is_fatal_custom_failure("builtin", error) is False


def test_regular_failure_is_not_fatal():
    assert is_fatal_custom_failure("custom", RuntimeError("boom")) is False


def test_collect_reraises_refused_instead_of_skipping():
    assistant = MagicMock(id="sub-1")
    assistant.name = "Sub"
    error = ExternalAgentRefused(REASON)

    with pytest.raises(ExternalAgentRefused) as raised:
        collect_custom_executors([assistant], [(None, error)])

    assert raised.value is error
    assert raised.value.code == 400
    assert raised.value.details == {"reason": REASON}


def test_collect_still_skips_regular_failure():
    ok, failing = MagicMock(id="a"), MagicMock(id="b")

    handles = collect_custom_executors([failing, ok], [(None, RuntimeError("boom")), ("handle", None)])

    assert handles == ["handle"]


def test_factory_build_of_refused_kind_raises_refused(refusing_kind):
    kind = refusing_kind({RunPath.chat})
    assistant = MagicMock(spec=Assistant)
    assistant.id = "sub-1"
    assistant.name = "Sub"
    assistant.type = kind.name
    factory = AssistantFactory(assistant=assistant, user=MagicMock(), request=AssistantChatRequest(text="hi"))

    with pytest.raises(ExternalAgentRefused) as raised:
        factory.build()

    assert raised.value.details == {"reason": REASON}
