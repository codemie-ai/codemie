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

"""S1-13 AC1: for one LiteLLM budget body the CodeMinion frame shows the assistant's text, HIDE off and on.

The assistant side is built offline: the openai SDK turns the body into its own status error (no request is sent),
and `AbstractAgent.send_error_response` classifies it through `handle_agent_exception` as in a real chat. The
CodeMinion side runs the same body through the gateway recorder's line builder and projects the stored event.
"""

from __future__ import annotations

import importlib
import json
from unittest.mock import MagicMock

import httpx
import openai
import pytest

import codemie.enterprise as enterprise
from codemie.agents.tools.agent import AbstractAgent
from codemie.configs import config
from codemie.rest_api.routers.integration_gateway_llm import _budget_line
from codemie.service.codeminions_chat.chat_projection import PageContext, project
from codemie.service.codeminions_chat.user_sessions import UserEvent

proxy_router = importlib.import_module("codemie.enterprise.litellm.proxy_router")

# The End User shape is LiteLLM's recorded sample; the project and key shapes are ASSUMED.
END_USER_BODY = (
    b'{"error":{"message":"ExceededBudget: End User=user@example.com over budget.'
    b' Spend=300.16, Budget=300.0","type":"budget_exceeded","param":null,"code":"400"}}'
)
PROJECT_BODY = (
    b'{"error":{"message":"Budget has been exceeded! Project=project-a Current cost: 120.5, Max budget: 100.0",'
    b'"type":"budget_exceeded","param":null,"code":"400"}}'
)
KEY_BODY = (
    b'{"error":{"message":"Budget has been exceeded! Current cost: 12.5, Max budget: 10.0",'
    b'"type":"budget_exceeded","param":null,"code":"400"}}'
)


class _Agent(AbstractAgent):
    pass


@pytest.fixture
def litellm_pipeline(monkeypatch) -> None:
    """The assistant's classifier pipeline with LiteLLM in it; no metric leaves the test."""
    monkeypatch.setattr(enterprise, "HAS_LITELLM", True)
    monkeypatch.setattr(config, "LLM_PROXY_ENABLED", True)
    monkeypatch.setattr(config, "LLM_PROXY_MODE", "lite_llm")
    monkeypatch.setattr(proxy_router, "send_log_metric", lambda *args, **kwargs: None)


def _sdk_error(status: int, body: bytes) -> openai.APIStatusError:
    client = openai.OpenAI(api_key="dummy-" + "credential", base_url="http://litellm.invalid/v1")
    request = httpx.Request("POST", "http://litellm.invalid/v1/chat/completions")
    response = httpx.Response(status, content=body, request=request, headers={"content-type": "application/json"})
    return client._make_status_error_from_response(response)


def _assistant_text(status: int, body: bytes) -> str:
    generator = MagicMock()
    _Agent().send_error_response(generator, None, _sdk_error(status, body), 0.0, [])
    generator.send.assert_called_once()
    return json.loads(generator.send.call_args[0][0])["generated"]


def _codeminion_text(status: int, body: bytes) -> str:
    payload = {"reason": "budget_exceeded", "scope": "user", "model": "gpt-4.1"}
    if (line := _budget_line(status, body)) is not None:
        payload["budget_line"] = line
    event = UserEvent.model_construct(
        seq=1, time="2026-11-25T00:00:00Z", kind="llm.refused", source="gateway", payload=payload
    )
    [frame] = project(event, PageContext())
    return frame.generated_chunk


@pytest.mark.parametrize("hide", [False, True])
@pytest.mark.parametrize("status", [400, 429])
@pytest.mark.parametrize(
    "body",
    [
        pytest.param(END_USER_BODY, id="end-user"),
        pytest.param(PROJECT_BODY, id="project"),
        pytest.param(KEY_BODY, id="key"),
    ],
)
def test_codeminion_budget_text_equals_assistant(litellm_pipeline, monkeypatch, hide, status, body):
    monkeypatch.setattr(config, "HIDE_AGENT_STREAMING_EXCEPTIONS", hide)
    if status == 429:
        assert isinstance(_sdk_error(status, body), openai.RateLimitError)

    assistant = _assistant_text(status, body)

    assert _codeminion_text(status, body) == assistant
    message = json.loads(body)["error"]["message"]
    assert (message in assistant) is not hide  # the line is really there with HIDE off, really absent with it on
