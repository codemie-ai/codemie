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

"""EPMCDME-18314: the Switchyard classifier never calls OpenAI directly in strict proxy mode."""

from __future__ import annotations

import asyncio
import logging
from unittest.mock import AsyncMock, patch

import pytest

from codemie.configs import config
from codemie.core.exceptions import DirectProviderDisabledError
from codemie.enterprise.switchyard.llm_clients import _ClassifierLlmClient


@pytest.fixture
def acompletion():
    with patch("codemie.enterprise.switchyard.llm_clients.litellm.acompletion", new_callable=AsyncMock) as mock:
        yield mock


@pytest.fixture
def proxy(monkeypatch):
    def configure(url: str, strict: bool) -> None:
        monkeypatch.setattr(config, "LITE_LLM_URL", url)
        monkeypatch.setattr(config, "LLM_PROXY_STRICT", strict)
        monkeypatch.setattr(config, "LLM_PROXY_ENABLED", True)
        monkeypatch.setattr(config, "LLM_PROXY_MODE", "lite_llm")

    return configure


@pytest.fixture
def guard_log(caplog):
    codemie_logger = logging.getLogger("codemie")
    codemie_logger.addHandler(caplog.handler)
    caplog.set_level(logging.WARNING)
    yield caplog
    codemie_logger.removeHandler(caplog.handler)


def _call():
    return asyncio.run(_ClassifierLlmClient("classifier-model")._call_litellm([], None))


def test_strict_refuses_classifier_without_litellm_url(proxy, acompletion):
    proxy("", strict=True)

    with pytest.raises(DirectProviderDisabledError):
        _call()

    acompletion.assert_not_awaited()


def test_classifier_without_litellm_url_warns_when_not_strict(proxy, acompletion, guard_log):
    proxy("", strict=False)

    _call()

    records = [r for r in guard_log.records if getattr(r, "purpose", None) == "chat"]
    assert len(records) == 1
    assert records[0].model == "classifier-model"
    acompletion.assert_awaited_once()


def test_classifier_through_litellm_url_is_not_a_direct_call(proxy, acompletion, guard_log):
    proxy("https://litellm.example", strict=True)

    _call()

    assert not [r for r in guard_log.records if getattr(r, "purpose", None) == "chat"]
    assert acompletion.await_args.kwargs["api_base"] == "https://litellm.example"
