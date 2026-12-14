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

"""EPMCDME-18314: image generation through the user's LiteLLM route."""

from __future__ import annotations

import json
from unittest.mock import patch

import pytest

from codemie.configs import config
from codemie.configs.llm_config import LLMModel
from codemie.core.constants import LLMProxyMode
from codemie.enterprise.litellm.image_client import get_litellm_image_params
from codemie.service.spend.spend_logs_metadata import KEY_RUN_ID, SPEND_LOGS_METADATA_HEADER


@pytest.fixture
def litellm_active(monkeypatch):
    monkeypatch.setattr(config, "LLM_PROXY_MODE", LLMProxyMode.lite_llm)
    monkeypatch.setattr(config, "LITE_LLM_URL", "https://litellm.example")
    monkeypatch.setattr(config, "LITE_LLM_APP_KEY", "app-key")
    with patch("codemie.enterprise.litellm.dependencies.is_litellm_enabled", return_value=True):
        yield


def _model():
    return LLMModel(base_name="gpt-image-1", deployment_name="gpt-image-1", enabled=True)


def _context(api_key):
    from codemie.rest_api.models.settings import LiteLLMContext, LiteLLMCredentials

    creds = LiteLLMCredentials(api_key=api_key) if api_key else None
    return LiteLLMContext(credentials=creds, current_project="proj", personal_project="jdoe")


def test_image_params_use_user_creds_and_budget_headers(litellm_active):
    with patch(
        "codemie.enterprise.litellm.image_client._generate_litellm_headers", return_value={"x-litellm-tags": "t"}
    ):
        params = get_litellm_image_params(_model(), _context("user-key"), "jdoe", "u-1")

    assert params.api_base == "https://litellm.example"
    assert params.api_key == "user-key"
    assert params.headers["x-litellm-tags"] == "t"
    # The spend header carries a run id, so it is built per image call, not once per tool build.
    assert SPEND_LOGS_METADATA_HEADER not in params.headers
    first, second = params.request_headers(), params.request_headers()
    run_ids = {json.loads(h[SPEND_LOGS_METADATA_HEADER])[KEY_RUN_ID] for h in (first, second)}
    assert len(run_ids) == 2


def test_image_params_app_key_attributes_budget_to_user(litellm_active, monkeypatch):
    monkeypatch.setattr(config, "LITE_LLM_TAGS_HEADER_VALUE", "default")
    monkeypatch.setattr(config, "LITE_LLM_PROJECTS_TO_TAGS_LIST", "")
    with (
        patch("codemie.enterprise.litellm.dependencies.check_user_budget"),
        patch("codemie.enterprise.litellm.llm_factory._get_direct_request_category_budget_id", return_value=None),
        patch("codemie.enterprise.litellm.llm_factory._mirror_budget_assignment"),
    ):
        params = get_litellm_image_params(_model(), None, "jdoe", "uid-1")

    assert params.api_key == "app-key"
    assert params.headers["x-litellm-customer-id"] == "jdoe"


def test_image_params_none_when_mode_internal(monkeypatch):
    monkeypatch.setattr(config, "LLM_PROXY_MODE", LLMProxyMode.internal)
    with patch("codemie.enterprise.litellm.dependencies.is_litellm_enabled", return_value=True):
        assert get_litellm_image_params(_model(), None, "jdoe") is None


def test_image_params_none_without_litellm_url(litellm_active, monkeypatch):
    monkeypatch.setattr(config, "LITE_LLM_URL", "")

    assert get_litellm_image_params(_model(), _context("user-key"), "jdoe", "u-1") is None
