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

"""EPMCDME-18314: strict LiteLLM proxy mode forbids direct provider fallbacks."""

from __future__ import annotations

import logging
from contextlib import ExitStack
from unittest.mock import patch

import pytest

from codemie.configs import config
from codemie.core import direct_provider_guard
from codemie.core.direct_provider_guard import guard_direct_provider, is_strict_proxy_mode
from codemie.core.exceptions import DirectProviderDisabledError, ExtendedHTTPException


def _proxy(strict: bool, enabled: bool = True, mode: str = "lite_llm") -> ExitStack:
    stack = ExitStack()
    stack.enter_context(patch.object(config, "LLM_PROXY_STRICT", strict))
    stack.enter_context(patch.object(config, "LLM_PROXY_ENABLED", enabled))
    stack.enter_context(patch.object(config, "LLM_PROXY_MODE", mode))
    return stack


@pytest.fixture
def guard_log(caplog):
    # The codemie logger does not propagate to root, so attach caplog's handler to it directly.
    guard_logger = logging.getLogger("codemie")
    guard_logger.addHandler(caplog.handler)
    caplog.set_level(logging.WARNING)
    yield caplog
    guard_logger.removeHandler(caplog.handler)


def test_strict_inactive_by_default():
    # The declared default, not the live value: a developer may export LLM_PROXY_STRICT=true.
    default = type(config).model_fields["LLM_PROXY_STRICT"].default
    assert default is False
    with _proxy(default):
        assert is_strict_proxy_mode() is False


@pytest.mark.parametrize(
    ("strict", "enabled", "mode", "expected"),
    [
        (True, True, "lite_llm", True),
        (True, False, "lite_llm", False),
        (True, True, "internal", False),
        (False, True, "lite_llm", False),
    ],
)
def test_strict_requires_enabled_and_lite_llm_mode(strict, enabled, mode, expected):
    with _proxy(strict, enabled, mode):
        assert is_strict_proxy_mode() is expected


def test_guard_raises_503_in_strict():
    with _proxy(True), pytest.raises(DirectProviderDisabledError) as exc_info:
        guard_direct_provider("chat", "azure_openai", "gpt-4.1")

    error = exc_info.value
    assert isinstance(error, ExtendedHTTPException)
    assert error.code == 503
    assert error.expected is True
    assert "chat" in error.message


def test_guard_warns_when_not_strict(guard_log):
    with _proxy(False):
        guard_direct_provider("chat", "azure_openai", "gpt-4.1")

    records = [r for r in guard_log.records if getattr(r, "purpose", None) == "chat"]
    assert len(records) == 1
    record = records[0]
    assert record.levelno == logging.WARNING
    assert record.provider == "azure_openai"
    assert record.model == "gpt-4.1"
    assert record.strict is False


def test_guard_opt_out_warns_in_strict(guard_log):
    with _proxy(True):
        guard_direct_provider("embeddings", "azure_openai", "ada", opt_out=True)

    records = [r for r in guard_log.records if getattr(r, "purpose", None) == "embeddings"]
    assert len(records) == 1
    assert records[0].strict is True


def test_warning_has_no_secrets(guard_log):
    with (
        _proxy(False),
        patch.object(config, "AZURE_OPENAI_API_KEY", "sk-secret"),
        patch.object(config, "AZURE_OPENAI_URL", "https://x"),
    ):
        guard_direct_provider("chat", "azure_openai", "gpt-4.1")

    assert guard_log.records, "expected a warning"
    assert "sk-secret" not in guard_log.text
    assert "https://x" not in guard_log.text


def test_error_text_names_the_reason():
    # Background jobs store str(error) as the failure reason (datasource index error).
    error = DirectProviderDisabledError("embeddings", "ada")

    assert "Direct provider access is disabled for embeddings" in str(error)
    assert "LLM_PROXY_STRICT" in str(error)
    assert "'ada'" in str(error)


def test_error_with_a_known_cause_names_it_and_its_fix():
    error = DirectProviderDisabledError(
        "image_generation", "dall-e-3", "LITE_LLM_URL is not set", "Set LITE_LLM_URL to the LiteLLM proxy address."
    )

    assert error.details == (
        "The managed LiteLLM route is not available for image_generation with model 'dall-e-3': "
        "LITE_LLM_URL is not set, and LLM_PROXY_STRICT forbids a direct provider fallback."
    )
    assert error.help == "Set LITE_LLM_URL to the LiteLLM proxy address."
    assert error.code == 503


@pytest.mark.parametrize(("enabled", "mode"), [(False, "lite_llm"), (True, "internal")])
def test_strict_flag_with_conflicting_proxy_settings_refuses_startup(enabled, mode):
    with _proxy(True, enabled, mode), pytest.raises(direct_provider_guard.StrictModeConfigError) as exc_info:
        direct_provider_guard.check_strict_mode_config()

    assert "LLM_PROXY_ENABLED" in str(exc_info.value)
    assert "LLM_PROXY_MODE" in str(exc_info.value)


@pytest.mark.parametrize(("enabled", "mode"), [(True, "lite_llm"), (False, "internal"), (True, "internal")])
def test_no_startup_check_when_strict_is_off(enabled, mode):
    with (
        _proxy(False, enabled, mode),
        patch.object(config, "LLM_PROXY_EMBEDDINGS_DISABLED", True),
        patch.object(config, "LLM_PROXY_STRICT_ALLOW_NATIVE_EMBEDDINGS", False),
    ):
        direct_provider_guard.check_strict_mode_config()


def test_strict_with_unapproved_native_embeddings_refuses_startup():
    with (
        _proxy(True),
        patch.object(config, "LLM_PROXY_EMBEDDINGS_DISABLED", True),
        patch.object(config, "LLM_PROXY_STRICT_ALLOW_NATIVE_EMBEDDINGS", False),
        pytest.raises(direct_provider_guard.StrictModeConfigError) as exc_info,
    ):
        direct_provider_guard.check_strict_mode_config()

    assert "LLM_PROXY_STRICT_ALLOW_NATIVE_EMBEDDINGS" in str(exc_info.value)


def test_strict_with_approved_native_embeddings_starts_and_warns(guard_log):
    with (
        _proxy(True),
        patch.object(config, "LLM_PROXY_EMBEDDINGS_DISABLED", True),
        patch.object(config, "LLM_PROXY_STRICT_ALLOW_NATIVE_EMBEDDINGS", True),
    ):
        direct_provider_guard.check_strict_mode_config()

    assert [r for r in guard_log.records if "LLM_PROXY_STRICT_ALLOW_NATIVE_EMBEDDINGS" in r.getMessage()]


@pytest.mark.parametrize(
    ("disabled", "approved", "expected"),
    [(False, False, False), (True, False, False), (False, True, False), (True, True, True)],
)
def test_native_embeddings_need_route_and_approval(disabled, approved, expected):
    with (
        patch.object(config, "LLM_PROXY_EMBEDDINGS_DISABLED", disabled),
        patch.object(config, "LLM_PROXY_STRICT_ALLOW_NATIVE_EMBEDDINGS", approved),
    ):
        assert direct_provider_guard.native_embeddings_allowed_in_strict() is expected
