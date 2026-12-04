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

import uuid
from unittest.mock import MagicMock, patch

import pytest

from codemie.agents.callbacks import agent_invoke_callback, agent_streaming_callback
from codemie.agents.callbacks.agent_invoke_callback import AgentInvokeCallback
from codemie.agents.callbacks.agent_streaming_callback import AgentStreamingCallback, ThoughtInMemoryStorage


@pytest.fixture(autouse=True)
def _no_brand(monkeypatch, tmp_path):
    monkeypatch.delenv("BRAND_CONFIG_PATH", raising=False)
    with patch("codemie.service.brand_label.brand_config_path", return_value=tmp_path / "none.yaml"):
        yield


def test_modules_take_label_from_source():
    with patch.object(agent_invoke_callback, "generic_thoughts_label", return_value="Acme Thoughts"):
        assert agent_invoke_callback.generic_thoughts_label() == "Acme Thoughts"
    assert agent_streaming_callback.generic_thoughts_label is agent_invoke_callback.generic_thoughts_label


def test_classes_default_to_legacy_label_without_brand():
    assert AgentStreamingCallback.GENERIC_TOOL_NAME == "CodeMie Thoughts"
    assert AgentInvokeCallback.GENERIC_TOOL_NAME == "CodeMie Thoughts"


def test_streaming_callback_emits_current_label():
    cb = AgentStreamingCallback(gen=MagicMock())
    storage = MagicMock()
    with (
        patch.object(AgentStreamingCallback, "GENERIC_TOOL_NAME", "Acme Thoughts"),
        patch.object(cb, "_get_storage", return_value=storage),
        patch.object(cb, "_send_thought"),
    ):
        cb.on_llm_start({}, ["p"], run_id=uuid.uuid4())
    assert storage.create_thought.call_args.kwargs["tool_name"] == "Acme Thoughts"


def test_invoke_callback_emits_current_label():
    cb = AgentInvokeCallback()
    with (
        patch.object(AgentInvokeCallback, "GENERIC_TOOL_NAME", "Acme Thoughts"),
        patch.object(cb, "set_current_thought") as set_thought,
    ):
        cb.on_llm_start({}, ["p"], run_id=uuid.uuid4())
    assert set_thought.call_args.kwargs["tool_name"] == "Acme Thoughts"


def test_streaming_storage_keeps_brand_label_spelling():
    # Brand label is stored as is, only when it is the label the callbacks write.
    with patch.object(AgentStreamingCallback, "GENERIC_TOOL_NAME", "MyProduct Thoughts"):
        thought = ThoughtInMemoryStorage().create_thought(uuid.uuid4(), AgentStreamingCallback.GENERIC_TOOL_NAME)
    assert thought.author_name == "MyProduct Thoughts"


def test_streaming_storage_keeps_legacy_title_case_for_default_label():
    thought = ThoughtInMemoryStorage().create_thought(uuid.uuid4(), AgentStreamingCallback.GENERIC_TOOL_NAME)
    assert thought.author_name == "Codemie Thoughts"


def test_streaming_storage_still_title_cases_other_tools():
    thought = ThoughtInMemoryStorage().create_thought(uuid.uuid4(), "my_tool")
    assert thought.author_name == "My Tool"


def test_invoke_callback_keeps_brand_label_spelling():
    cb = AgentInvokeCallback()
    with patch.object(AgentInvokeCallback, "GENERIC_TOOL_NAME", "MyProduct Thoughts"):
        cb.set_current_thought(tool_name=AgentInvokeCallback.GENERIC_TOOL_NAME, run_id=uuid.uuid4())
    thoughts = [t for per_author in cb._current_thoughts.values() for t in per_author.values()]
    assert [t.author_name for t in thoughts] == ["MyProduct Thoughts"]


def test_invoke_callback_keeps_legacy_title_case_for_default_label():
    cb = AgentInvokeCallback()
    cb.set_current_thought(tool_name=AgentInvokeCallback.GENERIC_TOOL_NAME, run_id=uuid.uuid4())
    thoughts = [t for per_author in cb._current_thoughts.values() for t in per_author.values()]
    assert [t.author_name for t in thoughts] == ["Codemie Thoughts"]
