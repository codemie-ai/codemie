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

"""Tests for LiteLLM model mapping (codemie.enterprise.litellm.models)."""

from unittest.mock import MagicMock, patch

import pytest


@pytest.fixture(autouse=True)
def _clear_litellm_caches():
    """Clear the per-user LiteLLM caches around each test to avoid cross-test contamination."""
    from codemie.enterprise.litellm.model_assignments import clear_user_model_caches

    clear_user_model_caches()
    yield
    clear_user_model_caches()


class TestMapLiteLLMToLLMModel:
    """Test map_litellm_to_llm_model() function."""

    def test_maps_basic_model_info(self):
        """Test maps basic model information from LiteLLM dict."""
        litellm_model = {
            "model_name": "azure/gpt-4",
            "model_info": {
                "litellm_provider": "azure",
                "id": "gpt-4",
                "label": "GPT-4",
                "enabled": True,
            },
        }

        from codemie.enterprise.litellm.models import map_litellm_to_llm_model

        result = map_litellm_to_llm_model(litellm_model)

        # Should map basic fields
        assert result.base_name == "azure/gpt-4"
        assert result.deployment_name == "azure/gpt-4"
        assert result.label == "GPT-4"
        assert result.enabled is True

    def test_maps_api_version(self):
        litellm_model = {
            "model_name": "azure/gpt-4",
            "litellm_params": {
                "api_version": "2025-04-01-preview",
            },
            "model_info": {
                "litellm_provider": "azure",
                "id": "gpt-4",
                "label": "GPT-4",
                "enabled": True,
            },
        }

        from codemie.enterprise.litellm.models import map_litellm_to_llm_model

        result = map_litellm_to_llm_model(litellm_model)

        assert result.api_version == "2025-04-01-preview"

    def test_maps_max_output_tokens_when_present(self):
        litellm_model = {
            "model_name": "azure/gpt-4",
            "model_info": {
                "litellm_provider": "azure",
                "id": "gpt-4",
                "label": "GPT-4",
                "enabled": True,
                "max_output_tokens": 32768,
            },
        }

        from codemie.enterprise.litellm.models import map_litellm_to_llm_model

        result = map_litellm_to_llm_model(litellm_model)

        assert result.max_output_tokens == 32768

    @pytest.mark.parametrize(
        ("litellm_provider", "underlying_model"),
        [
            ("bedrock", "bedrock/us.anthropic.claude-opus-5-5-v1"),
            ("bedrock_converse", "bedrock/converse/us.anthropic.claude-sonnet-5-v1:0"),
            ("anthropic", None),
            ("vertex_ai-anthropic_models", None),
        ],
    )
    def test_flags_claude_family_behind_alias(self, litellm_provider, underlying_model):
        litellm_model = {
            "model_name": "opus-latest",
            "litellm_params": {"model": underlying_model} if underlying_model else {},
            "model_info": {"litellm_provider": litellm_provider, "id": "opus-latest", "enabled": True},
        }

        from codemie.enterprise.litellm.models import map_litellm_to_llm_model

        result = map_litellm_to_llm_model(litellm_model)

        assert result.claude_family is True

    @pytest.mark.parametrize(
        ("litellm_params", "model_info_base_model"),
        [
            (
                {"model": "bedrock/converse/arn:aws:bedrock:us-east-1:123:application-inference-profile/abc"},
                "us.anthropic.claude-opus-5-5-v1",
            ),
            (
                {
                    "model": "bedrock/arn:aws:bedrock:us-east-1:123:application-inference-profile/abc",
                    "base_model": "anthropic.claude-opus-5-5-v1",
                },
                None,
            ),
        ],
    )
    def test_flags_claude_family_from_base_model(self, litellm_params, model_info_base_model):
        model_info = {"litellm_provider": "bedrock_converse", "id": "opus-arn", "enabled": True}
        if model_info_base_model:
            model_info["base_model"] = model_info_base_model
        litellm_model = {"model_name": "opus-arn", "litellm_params": litellm_params, "model_info": model_info}

        from codemie.enterprise.litellm.models import map_litellm_to_llm_model

        result = map_litellm_to_llm_model(litellm_model)

        assert result.claude_family is True

    @pytest.mark.parametrize(
        ("litellm_provider", "underlying_model"),
        [
            ("bedrock", "bedrock/qwen.qwen3-coder-480b-a35b-v1:0"),
            ("bedrock", "bedrock/us.xai.grok-4.6"),
            ("bedrock_converse", "bedrock/converse/moonshotai.kimi-k2.5"),
            ("azure", "azure/codemie-gpt-4.1-2025-04-14"),
            ("vertex_ai", "vertex_ai/gemini-3.1-pro-preview"),
            ("bedrock", None),
        ],
    )
    def test_does_not_flag_other_models_as_claude_family(self, litellm_provider, underlying_model):
        litellm_model = {
            "model_name": "some-model",
            "litellm_params": {"model": underlying_model} if underlying_model else {},
            "model_info": {"litellm_provider": litellm_provider, "id": "some-model", "enabled": True},
        }

        from codemie.enterprise.litellm.models import map_litellm_to_llm_model

        result = map_litellm_to_llm_model(litellm_model)

        assert result.claude_family is False

    def test_claude_family_is_not_serialized(self):
        litellm_model = {
            "model_name": "opus-latest",
            "litellm_params": {"model": "bedrock/us.anthropic.claude-opus-5-5-v1"},
            "model_info": {"litellm_provider": "bedrock", "id": "opus-latest", "enabled": True},
        }

        from codemie.enterprise.litellm.models import map_litellm_to_llm_model

        result = map_litellm_to_llm_model(litellm_model)

        assert "claude_family" not in result.model_dump()
        assert "claude_family" not in result.model_dump_json()

    def test_maps_max_output_tokens_when_absent(self):
        litellm_model = {
            "model_name": "azure/gpt-4",
            "model_info": {
                "litellm_provider": "azure",
                "id": "gpt-4",
                "label": "GPT-4",
                "enabled": True,
            },
        }

        from codemie.enterprise.litellm.models import map_litellm_to_llm_model

        result = map_litellm_to_llm_model(litellm_model)

        assert result.max_output_tokens is None

    def test_handles_empty_api_version_correctly(self):
        litellm_model = {
            "model_name": "azure/gpt-4",
            "model_info": {
                "litellm_provider": "azure",
                "id": "gpt-4",
                "label": "GPT-4",
                "enabled": True,
            },
        }

        from codemie.enterprise.litellm.models import map_litellm_to_llm_model

        result = map_litellm_to_llm_model(litellm_model)

        assert result.api_version is None

    def test_maps_provider_strings_correctly(self):
        """Test maps various provider strings to LLMProvider enum."""
        from codemie.configs.llm_config import LLMProvider
        from codemie.enterprise.litellm.models import map_litellm_to_llm_model

        test_cases = [
            ("openai", LLMProvider.AZURE_OPENAI),
            ("azure", LLMProvider.AZURE_OPENAI),
            ("bedrock", LLMProvider.AWS_BEDROCK),
            ("bedrock_converse", LLMProvider.AWS_BEDROCK),
            ("vertex_ai", LLMProvider.GOOGLE_VERTEX_AI),
            ("anthropic", LLMProvider.ANTHROPIC),
            ("unknown", LLMProvider.AZURE_OPENAI),  # Falls back to AZURE_OPENAI
        ]

        for provider_str, expected_provider in test_cases:
            litellm_model = {
                "model_name": f"{provider_str}/test-model",
                "model_info": {
                    "litellm_provider": provider_str,
                },
            }

            result = map_litellm_to_llm_model(litellm_model)
            assert result.provider == expected_provider, f"Failed for provider: {provider_str}"

    def test_maps_features_correctly(self):
        """Test maps model features to LLMFeatures."""
        litellm_model = {
            "model_name": "azure/gpt-4",
            "model_info": {
                "supports_native_streaming": True,
                "supports_function_calling": True,
                "supports_system_messages": True,
                "top_p": True,
                "supported_openai_params": [
                    "temperature",
                    "max_tokens",
                    "parallel_tool_calls",
                ],
            },
        }

        from codemie.enterprise.litellm.models import map_litellm_to_llm_model

        result = map_litellm_to_llm_model(litellm_model)

        # Should map features
        assert result.features.streaming is True
        assert result.features.tools is True
        assert result.features.system_prompt is True
        assert result.features.parallel_tool_calls is True
        assert result.features.temperature is True
        assert result.features.max_tokens is True
        assert result.features.top_p is True

    def test_handles_missing_features(self):
        """Test handles missing or false feature flags."""
        litellm_model = {
            "model_name": "azure/test-model",
            "model_info": {
                "supports_native_streaming": False,
                "supports_function_calling": False,
                "top_p": False,
                "supported_openai_params": [],  # No params
            },
        }

        from codemie.enterprise.litellm.models import map_litellm_to_llm_model

        result = map_litellm_to_llm_model(litellm_model)

        # Should handle missing features
        assert result.features.streaming is False
        assert result.features.tools is False
        assert result.features.parallel_tool_calls is False
        assert result.features.temperature is False
        assert result.features.max_tokens is False
        assert result.features.top_p is False

    def test_maps_effort_from_supports_output_config_and_ceiling_flags(self):
        """supports_output_config gates effort support; supports_max_reasoning_effort widens
        the ceiling to include 'max'."""
        litellm_model = {
            "model_name": "bedrock/claude-sonnet-5",
            "model_info": {
                "supports_output_config": True,
                "supports_max_reasoning_effort": True,
            },
        }

        from codemie.enterprise.litellm.models import map_litellm_to_llm_model

        result = map_litellm_to_llm_model(litellm_model)

        assert result.features.effort == ["low", "medium", "high", "max"]

    def test_effort_is_none_when_supports_output_config_absent(self):
        """A model lacking supports_output_config entirely (not merely False) gets no
        features.effort declaration."""
        litellm_model = {
            "model_name": "bedrock/claude-4-5-haiku",
            "model_info": {},
        }

        from codemie.enterprise.litellm.models import map_litellm_to_llm_model

        result = map_litellm_to_llm_model(litellm_model)

        assert result.features.effort is None

    def test_claude_effort_from_max_flag_when_output_config_dropped(self):
        """litellm.get_model_info() drops supports_output_config; a Claude model still qualifies
        through supports_max_reasoning_effort / supports_xhigh_reasoning_effort."""
        from codemie.enterprise.litellm.models import map_litellm_to_llm_model

        sonnet_4_6 = {
            "model_name": "claude-sonnet-4-6",
            "litellm_params": {"model": "bedrock/us.anthropic.claude-sonnet-4-6"},
            "model_info": {"supports_reasoning": True, "supports_max_reasoning_effort": True},
        }
        sonnet_4_5 = {
            "model_name": "claude-4-5-sonnet",
            "litellm_params": {"model": "bedrock/us.anthropic.claude-sonnet-4-5-20250929-v1:0"},
            "model_info": {"supports_reasoning": True},
        }

        assert map_litellm_to_llm_model(sonnet_4_6).features.effort == ["low", "medium", "high", "max"]
        assert map_litellm_to_llm_model(sonnet_4_5).features.effort is None

    @staticmethod
    def _effort_of(model_name: str, provider: str, deployment: str | None = None, **flags):
        from codemie.enterprise.litellm.models import map_litellm_to_llm_model

        entry = {"model_name": model_name, "model_info": {"litellm_provider": provider, **flags}}
        if deployment is not None:
            entry["litellm_params"] = {"model": deployment}
        return map_litellm_to_llm_model(entry).features.effort

    def test_effort_reasoning_only_openai(self):
        """A reasoning model without output_config (GPT-5.x, o-series) declares low..high."""
        assert self._effort_of("gpt-5", "azure", supports_reasoning=True) == ["low", "medium", "high"]
        assert self._effort_of("gpt-5.2", "azure", supports_reasoning=True, supports_xhigh_reasoning_effort=True) == [
            "low",
            "medium",
            "high",
            "xhigh",
        ]

    def test_effort_reasoning_only_deepseek(self):
        assert self._effort_of(
            "deepseek-reasoner", "deepseek", "deepseek/deepseek-reasoner", supports_reasoning=True
        ) == ["low", "medium", "high"]

    def test_effort_claude_reasoning_without_output_config_is_none(self):
        """Claude 4.5 reports supports_reasoning but rejects output_config.effort."""
        assert (
            self._effort_of(
                "claude-sonnet-4-5", "bedrock", "bedrock/anthropic.claude-sonnet-4-5", supports_reasoning=True
            )
            is None
        )

    def test_effort_claude_with_output_config_unchanged(self):
        assert self._effort_of(
            "claude-opus-4-6",
            "bedrock",
            "bedrock/anthropic.claude-opus-4-6",
            supports_reasoning=True,
            supports_output_config=True,
            supports_max_reasoning_effort=True,
        ) == ["low", "medium", "high", "max"]

    def test_effort_gemini_capped_at_high(self):
        """Gemini is detected by deployment id and never exceeds high, whatever the flags say."""
        assert self._effort_of(
            "pro-model",
            "vertex_ai",
            "vertex_ai/gemini-3-pro-preview",
            supports_reasoning=True,
            supports_xhigh_reasoning_effort=True,
            supports_max_reasoning_effort=True,
        ) == ["low", "medium", "high"]

    def test_effort_no_flags_is_none(self):
        assert self._effort_of("gpt-4.1", "azure", "azure/gpt-4.1") is None

    def test_temperature_false_when_supports_sampling_params_false(self):
        """'temperature' being in supported_openai_params is not enough — a model whose
        supports_sampling_params is explicitly False must still resolve features.temperature
        to False, since the underlying request path unconditionally rejects temperature
        for such models."""
        litellm_model = {
            "model_name": "bedrock/claude-opus-4-7",
            "model_info": {
                "supported_openai_params": ["temperature"],
                "supports_sampling_params": False,
            },
        }

        from codemie.enterprise.litellm.models import map_litellm_to_llm_model

        result = map_litellm_to_llm_model(litellm_model)

        assert result.features.temperature is False

    def test_maps_cost_information(self):
        """Test maps cost information when available."""
        litellm_model = {
            "model_name": "azure/gpt-4",
            "model_info": {
                "input_cost_per_token": 0.00003,
                "output_cost_per_token": 0.00006,
                "cache_read_input_token_cost": 0.000015,
                "cache_creation_input_token_cost": 0.0000375,
                "cache_creation_input_token_cost_above_1hr": 0.00006,
            },
        }

        from codemie.enterprise.litellm.models import map_litellm_to_llm_model

        result = map_litellm_to_llm_model(litellm_model)

        # Should map cost information
        assert result.cost is not None
        assert result.cost.input == 0.00003
        assert result.cost.output == 0.00006
        assert result.cost.cache_read_input_token_cost == 0.000015
        assert result.cost.cache_creation_input_token_cost == 0.0000375
        assert result.cost.cache_creation_input_token_cost_above_1hr == 0.00006

    def test_maps_per_second_cost_for_duration_priced_models(self):
        litellm_model = {
            "model_name": "whisper-1",
            "model_info": {"mode": "audio_transcription", "input_cost_per_second": 0.0001},
        }

        from codemie.enterprise.litellm.models import map_litellm_to_llm_model

        result = map_litellm_to_llm_model(litellm_model)

        assert result.cost is not None
        assert result.cost.input_cost_per_second == 0.0001
        assert result.cost.input == 0.0
        assert result.cost.output == 0.0

    def test_token_priced_model_has_no_per_second_cost(self):
        litellm_model = {
            "model_name": "azure/gpt-4",
            "model_info": {"input_cost_per_token": 0.00003, "output_cost_per_token": 0.00006},
        }

        from codemie.enterprise.litellm.models import map_litellm_to_llm_model

        result = map_litellm_to_llm_model(litellm_model)

        assert result.cost.input_cost_per_second is None

    def test_input_price_alone_does_not_create_a_cost(self):
        litellm_model = {"model_name": "azure/test-model", "model_info": {"input_cost_per_token": 0.00003}}

        from codemie.enterprise.litellm.models import map_litellm_to_llm_model

        assert map_litellm_to_llm_model(litellm_model).cost is None

    def test_handles_missing_cost_information(self):
        """Test handles missing cost information (returns None)."""
        litellm_model = {
            "model_name": "azure/test-model",
            "model_info": {},  # No cost info
        }

        from codemie.enterprise.litellm.models import map_litellm_to_llm_model

        result = map_litellm_to_llm_model(litellm_model)

        # Should have None cost
        assert result.cost is None

    def test_maps_default_categories(self):
        """Test maps default_for_categories correctly."""
        from codemie.configs.llm_config import ModelCategory

        litellm_model = {
            "model_name": "azure/gpt-4",
            "model_info": {
                "default_for_categories": ["global", "chat", "code"],
            },
        }

        from codemie.enterprise.litellm.models import map_litellm_to_llm_model

        result = map_litellm_to_llm_model(litellm_model)

        # Should map categories
        assert ModelCategory.GLOBAL in result.default_for_categories
        assert ModelCategory.CHAT in result.default_for_categories
        assert ModelCategory.CODE in result.default_for_categories

    def test_handles_invalid_categories_gracefully(self):
        """Test handles invalid category strings (logs warning, skips)."""
        litellm_model = {
            "model_name": "azure/gpt-4",
            "model_info": {
                "default_for_categories": ["global", "invalid_category", "chat"],
            },
        }

        with patch("codemie.configs.logger") as mock_logger:
            from codemie.enterprise.litellm.models import map_litellm_to_llm_model

            result = map_litellm_to_llm_model(litellm_model)

            # Should have logged warning for invalid category
            mock_logger.warning.assert_called_once()
            warning_msg = mock_logger.warning.call_args[0][0]
            assert "invalid_category" in warning_msg

            # Should have skipped invalid category
            from codemie.configs.llm_config import ModelCategory

            assert ModelCategory.GLOBAL in result.default_for_categories
            # Invalid category should not be present
            category_values = [cat.value for cat in result.default_for_categories]
            assert "invalid_category" not in category_values

    def test_sets_default_flag_when_global_category_present(self):
        """Test sets default=True when GLOBAL category present."""

        litellm_model = {
            "model_name": "azure/gpt-4",
            "model_info": {
                "default_for_categories": ["global"],
            },
        }

        from codemie.enterprise.litellm.models import map_litellm_to_llm_model

        result = map_litellm_to_llm_model(litellm_model)

        # Should set default flag
        assert result.default is True

    def test_maps_multimodal_flag(self):
        """Test maps supports_vision to multimodal."""
        litellm_model = {
            "model_name": "azure/gpt-4-vision",
            "model_info": {
                "supports_vision": True,
            },
        }

        from codemie.enterprise.litellm.models import map_litellm_to_llm_model

        result = map_litellm_to_llm_model(litellm_model)

        # Should map multimodal
        assert result.multimodal is True

    def test_maps_supports_image_generation_flag(self):
        """Test maps supports_image_generation capability."""
        litellm_model = {
            "model_name": "azure/gpt-image",
            "model_info": {
                "supports_image_generation": True,
            },
        }

        from codemie.enterprise.litellm.models import map_litellm_to_llm_model

        result = map_litellm_to_llm_model(litellm_model)

        assert result.supports_image_generation is True

    def test_maps_react_agent_from_function_calling(self):
        """Test sets react_agent based on function calling support."""
        # Model WITH function calling should have react_agent=False
        litellm_model_with_tools = {
            "model_name": "azure/gpt-4",
            "model_info": {
                "supports_function_calling": True,
            },
        }

        from codemie.enterprise.litellm.models import map_litellm_to_llm_model

        result_with_tools = map_litellm_to_llm_model(litellm_model_with_tools)
        assert result_with_tools.react_agent is False

        # Model WITHOUT function calling should have react_agent=True
        litellm_model_without_tools = {
            "model_name": "azure/test-model",
            "model_info": {
                "supports_function_calling": False,
            },
        }

        result_without_tools = map_litellm_to_llm_model(litellm_model_without_tools)
        assert result_without_tools.react_agent is True

    def test_maps_litellm_router_declaration(self):
        """Test maps litellm_router from the live proxy's model_info."""
        litellm_model = {
            "model_name": "azure/auto-router",
            "model_info": {
                "litellm_router": {"is_router": True},
            },
        }

        from codemie.enterprise.litellm.models import map_litellm_to_llm_model

        result = map_litellm_to_llm_model(litellm_model)

        assert result.is_declared_litellm_router() is True

    def test_handles_missing_litellm_router(self):
        """Test litellm_router stays None when the live proxy doesn't declare it."""
        litellm_model = {
            "model_name": "azure/gpt-4",
            "model_info": {},
        }

        from codemie.enterprise.litellm.models import map_litellm_to_llm_model

        result = map_litellm_to_llm_model(litellm_model)

        assert result.litellm_router is None
        assert result.is_declared_litellm_router() is False

    def test_handles_invalid_litellm_router_gracefully(self):
        """Test handles a malformed litellm_router dict (logs warning, skips)."""
        litellm_model = {
            "model_name": "azure/auto-router",
            "model_info": {
                "litellm_router": {"is_router": "not-a-bool-and-not-coercible"},
            },
        }

        with patch("codemie.configs.logger") as mock_logger:
            from codemie.enterprise.litellm.models import map_litellm_to_llm_model

            result = map_litellm_to_llm_model(litellm_model)

            assert result.litellm_router is None
            mock_logger.warning.assert_called_once()
            warning_msg = mock_logger.warning.call_args[0][0]
            assert "litellm_router" in warning_msg

    def test_handles_max_completion_tokens_param(self):
        """Test recognizes max_completion_tokens as max_tokens support."""
        litellm_model = {
            "model_name": "azure/gpt-4",
            "model_info": {
                "supported_openai_params": ["max_completion_tokens"],
            },
        }

        from codemie.enterprise.litellm.models import map_litellm_to_llm_model

        result = map_litellm_to_llm_model(litellm_model)

        # Should recognize max_completion_tokens as max_tokens support
        assert result.features.max_tokens is True


class TestGetUserAllowedModels:
    """Test get_user_allowed_models() function."""

    def test_returns_none_when_no_credentials(self):
        """Test returns None when user has no LiteLLM credentials."""
        with patch("codemie.enterprise.litellm.credentials.get_personal_litellm_credentials", return_value=None):
            from codemie.enterprise.litellm.models import get_user_allowed_models

            result = get_user_allowed_models(user_id="test-user", user_applications=["app1"])

            assert result is None

    def test_returns_empty_models_when_service_unavailable(self):
        """Test returns empty models (not None) when LiteLLM service is not available."""
        from codemie.rest_api.models.settings import LiteLLMCredentials

        mock_credentials = LiteLLMCredentials(api_key="sk-test", url="http://localhost:4000")

        with patch(
            "codemie.enterprise.litellm.credentials.get_personal_litellm_credentials", return_value=mock_credentials
        ):
            with patch("codemie.enterprise.litellm.dependencies.get_litellm_service_or_none", return_value=None):
                from codemie.enterprise.litellm.models import get_user_allowed_models

                result = get_user_allowed_models(user_id="test-user", user_applications=["app1"])

                assert result is not None
                assert result.chat_models == []
                assert result.embedding_models == []

    def test_returns_empty_models_when_no_models_available(self):
        """Test returns empty models (not None) when the proxy lists no models for the key."""
        from codemie.rest_api.models.settings import LiteLLMCredentials

        mock_credentials = LiteLLMCredentials(api_key="sk-test", url="http://localhost:4000")
        mock_service = MagicMock()
        mock_service.get_available_models.return_value = []
        mock_service.get_key_spending_info.return_value = {"models": []}

        with patch(
            "codemie.enterprise.litellm.credentials.get_personal_litellm_credentials", return_value=mock_credentials
        ):
            with patch(
                "codemie.enterprise.litellm.dependencies.get_litellm_service_or_none", return_value=mock_service
            ):
                from codemie.enterprise.litellm.models import get_user_allowed_models

                result = get_user_allowed_models(user_id="test-user", user_applications=["app1"])

                assert result is not None
                assert result.chat_models == []

    def test_maps_and_separates_chat_and_embedding_models(self):
        """Test maps models and separates into chat and embedding lists."""
        from codemie.rest_api.models.settings import LiteLLMCredentials

        mock_credentials = LiteLLMCredentials(api_key="sk-test", url="http://localhost:4000")

        # Mock raw models from service
        raw_models = [
            {
                "model_name": "azure/gpt-4",
                "model_info": {
                    "mode": "chat",
                    "litellm_provider": "azure",
                    "enabled": True,
                },
            },
            {
                "model_name": "azure/text-embedding-ada-002",
                "model_info": {
                    "mode": "embedding",
                    "litellm_provider": "azure",
                    "enabled": True,
                },
            },
            {
                "model_name": "bedrock/claude-3-5-sonnet-20241022",
                "model_info": {
                    "mode": "chat",
                    "litellm_provider": "bedrock",
                    "enabled": True,
                },
            },
        ]

        mock_service = MagicMock()
        mock_service.get_available_models.return_value = raw_models
        # Mock assignments to include all models
        mock_service.get_key_spending_info.return_value = {
            "models": ["azure/gpt-4", "azure/text-embedding-ada-002", "bedrock/claude-3-5-sonnet-20241022"],
        }

        with patch(
            "codemie.enterprise.litellm.credentials.get_personal_litellm_credentials", return_value=mock_credentials
        ):
            with patch(
                "codemie.enterprise.litellm.dependencies.get_litellm_service_or_none", return_value=mock_service
            ):
                from codemie.enterprise.litellm.models import get_user_allowed_models

                result = get_user_allowed_models(user_id="test-user", user_applications=["app1"])

                # Should have separated models
                assert result is not None
                assert len(result.chat_models) == 2
                assert len(result.embedding_models) == 1

                # Verify chat models
                chat_names = [m.base_name for m in result.chat_models]
                assert "azure/gpt-4" in chat_names
                assert "bedrock/claude-3-5-sonnet-20241022" in chat_names

                # Verify embedding models
                embedding_names = [m.base_name for m in result.embedding_models]
                assert "azure/text-embedding-ada-002" in embedding_names

    def test_skips_disabled_models(self):
        """Test skips models with enabled=False."""
        from codemie.rest_api.models.settings import LiteLLMCredentials

        mock_credentials = LiteLLMCredentials(api_key="sk-test", url="http://localhost:4000")

        raw_models = [
            {
                "model_name": "azure/gpt-4",
                "model_info": {
                    "mode": "chat",
                    "enabled": True,
                },
            },
            {
                "model_name": "azure/gpt-3.5",
                "model_info": {
                    "mode": "chat",
                    "enabled": False,  # Disabled
                },
            },
        ]

        mock_service = MagicMock()
        mock_service.get_available_models.return_value = raw_models
        # Mock assignments to include both models (test will skip disabled anyway)
        mock_service.get_key_spending_info.return_value = {
            "models": ["azure/gpt-4", "azure/gpt-3.5"],
        }

        with patch(
            "codemie.enterprise.litellm.credentials.get_personal_litellm_credentials", return_value=mock_credentials
        ):
            with patch(
                "codemie.enterprise.litellm.dependencies.get_litellm_service_or_none", return_value=mock_service
            ):
                from codemie.enterprise.litellm.models import get_user_allowed_models

                result = get_user_allowed_models(user_id="test-user", user_applications=["app1"])

                # Should only have the enabled model
                assert len(result.chat_models) == 1
                assert result.chat_models[0].base_name == "azure/gpt-4"

    def test_deduplicates_models_by_base_name(self):
        """Test deduplicates models with same base_name (keeps last one)."""
        from codemie.rest_api.models.settings import LiteLLMCredentials

        mock_credentials = LiteLLMCredentials(api_key="sk-test", url="http://localhost:4000")

        raw_models = [
            {
                "model_name": "azure/gpt-4",
                "model_info": {
                    "mode": "chat",
                    "enabled": True,
                    "label": "GPT-4 v1",
                },
            },
            {
                "model_name": "azure/gpt-4",  # Duplicate
                "model_info": {
                    "mode": "chat",
                    "enabled": True,
                    "label": "GPT-4 v2",
                },
            },
        ]

        mock_service = MagicMock()
        mock_service.get_available_models.return_value = raw_models
        mock_service.get_key_spending_info.return_value = {
            "models": ["azure/gpt-4"],
        }

        with patch(
            "codemie.enterprise.litellm.credentials.get_personal_litellm_credentials", return_value=mock_credentials
        ):
            with patch(
                "codemie.enterprise.litellm.dependencies.get_litellm_service_or_none", return_value=mock_service
            ):
                from codemie.enterprise.litellm.models import get_user_allowed_models

                result = get_user_allowed_models(user_id="test-user", user_applications=["app1"])

                # Should only have one model (last one wins)
                assert len(result.chat_models) == 1
                assert result.chat_models[0].label == "GPT-4 v2"

    def test_handles_unknown_model_mode(self):
        """Test handles unknown model mode (defaults to CHAT)."""
        from codemie.rest_api.models.settings import LiteLLMCredentials

        mock_credentials = LiteLLMCredentials(api_key="sk-test", url="http://localhost:4000")

        raw_models = [
            {
                "model_name": "azure/test-model",
                "model_info": {
                    "mode": "unknown_mode",  # Invalid mode
                    "enabled": True,
                },
            },
        ]

        mock_service = MagicMock()
        mock_service.get_available_models.return_value = raw_models
        mock_service.get_key_spending_info.return_value = {
            "models": ["azure/test-model"],
        }

        with patch(
            "codemie.enterprise.litellm.credentials.get_personal_litellm_credentials", return_value=mock_credentials
        ):
            with patch(
                "codemie.enterprise.litellm.dependencies.get_litellm_service_or_none", return_value=mock_service
            ):
                with patch("codemie.configs.logger") as mock_logger:
                    from codemie.enterprise.litellm.models import get_user_allowed_models

                    result = get_user_allowed_models(user_id="test-user", user_applications=["app1"])

                    # Should default to chat models
                    assert len(result.chat_models) == 1
                    assert result.chat_models[0].base_name == "azure/test-model"

                    # Should log warning
                    mock_logger.warning.assert_called_once()
                    warning_msg = mock_logger.warning.call_args[0][0]
                    assert "unknown_mode" in warning_msg

    def test_handles_model_mapping_errors(self):
        """Test handles errors during model mapping (logs error, skips model)."""
        from codemie.rest_api.models.settings import LiteLLMCredentials

        mock_credentials = LiteLLMCredentials(api_key="sk-test", url="http://localhost:4000")

        raw_models = [
            {
                "model_name": "azure/good-model",
                "model_info": {
                    "mode": "chat",
                    "enabled": True,
                },
            },
            {
                "model_name": "azure/bad-model",
                "model_info": {"default_for_categories": 5},  # not iterable: raises during mapping
            },
            "not-a-dict",  # malformed entry is skipped without aborting the listing
        ]

        mock_service = MagicMock()
        mock_service.get_available_models.return_value = raw_models
        mock_service.get_key_spending_info.return_value = {
            "models": ["azure/good-model", "azure/bad-model"],
        }

        with patch(
            "codemie.enterprise.litellm.credentials.get_personal_litellm_credentials", return_value=mock_credentials
        ):
            with patch(
                "codemie.enterprise.litellm.dependencies.get_litellm_service_or_none", return_value=mock_service
            ):
                with patch("codemie.configs.logger") as mock_logger:
                    from codemie.enterprise.litellm.models import get_user_allowed_models

                    result = get_user_allowed_models(user_id="test-user", user_applications=["app1"])

                    # Should have one valid model (error model skipped)
                    assert len(result.chat_models) == 1
                    assert result.chat_models[0].base_name == "azure/good-model"

                    # Should log error
                    mock_logger.error.assert_called_once()
                    error_msg = mock_logger.error.call_args[0][0]
                    assert "Error mapping model" in error_msg

    def test_logs_info_messages(self):
        """Test logs appropriate info messages."""
        from codemie.rest_api.models.settings import LiteLLMCredentials

        mock_credentials = LiteLLMCredentials(api_key="sk-test", url="http://localhost:4000")

        raw_models = [
            {
                "model_name": "azure/gpt-4",
                "model_info": {
                    "mode": "chat",
                    "enabled": True,
                },
            },
            {
                "model_name": "azure/text-embedding-ada-002",
                "model_info": {
                    "mode": "embedding",
                    "enabled": True,
                },
            },
        ]

        mock_service = MagicMock()
        mock_service.get_available_models.return_value = raw_models
        mock_service.get_key_spending_info.return_value = {
            "models": ["azure/gpt-4", "azure/text-embedding-ada-002"],
        }

        with (
            patch(
                "codemie.enterprise.litellm.credentials.get_personal_litellm_credentials", return_value=mock_credentials
            ),
            patch("codemie.enterprise.litellm.dependencies.get_litellm_service_or_none", return_value=mock_service),
            patch("codemie.configs.logger") as mock_logger,
        ):
            from codemie.enterprise.litellm.models import get_user_allowed_models

            get_user_allowed_models(user_id="test-user", user_applications=["app1"])

            # Should log success with counts
            info_calls = [call[0][0] for call in mock_logger.info.call_args_list]
            assert any("Fetched" in msg and "chat models" in msg and "embedding models" in msg for msg in info_calls)

    def test_passes_user_credentials_to_service(self):
        """Test passes user's API key to service for model fetching."""
        from codemie.rest_api.models.settings import LiteLLMCredentials

        mock_credentials = LiteLLMCredentials(api_key="sk-user-specific", url="http://localhost:4000")

        mock_service = MagicMock()
        mock_service.get_available_models.return_value = [
            {
                "model_name": "azure/gpt-4",
                "model_info": {
                    "mode": "chat",
                    "enabled": True,
                },
            }
        ]
        mock_service.get_key_spending_info.return_value = {
            "models": ["azure/gpt-4"],
        }

        with (
            patch(
                "codemie.enterprise.litellm.credentials.get_personal_litellm_credentials", return_value=mock_credentials
            ),
            patch("codemie.enterprise.litellm.dependencies.get_litellm_service_or_none", return_value=mock_service),
        ):
            from codemie.enterprise.litellm.models import get_user_allowed_models

            get_user_allowed_models(user_id="test-user", user_applications=["app1"])

            # Should have called service with user's API key
            mock_service.get_available_models.assert_called_once_with(
                user_id="test-user",
                api_key="sk-user-specific",
            )


class TestGetUserAllowedModelsWithFiltering:
    """Test get_user_allowed_models() with application-level filtering."""

    def test_filters_models_by_assignments(self):
        """Test filters proxy response to only assigned models."""
        from codemie.rest_api.models.settings import LiteLLMCredentials

        mock_credentials = LiteLLMCredentials(api_key="sk-user-key", url="http://localhost:4000")

        # Proxy returns all account models (unfiltered)
        raw_models = [
            {
                "model_name": "azure/gpt-4",
                "model_info": {"mode": "chat", "enabled": True},
            },
            {
                "model_name": "azure/gpt-3.5-turbo",
                "model_info": {"mode": "chat", "enabled": True},
            },
            {
                "model_name": "bedrock/claude-3-5-sonnet",
                "model_info": {"mode": "chat", "enabled": True},
            },
        ]

        mock_service = MagicMock()
        mock_service.get_available_models.return_value = raw_models
        # User only assigned to 2 models
        mock_service.get_key_spending_info.return_value = {
            "models": ["azure/gpt-4", "bedrock/claude-3-5-sonnet"],
        }

        with patch(
            "codemie.enterprise.litellm.credentials.get_personal_litellm_credentials", return_value=mock_credentials
        ):
            with patch(
                "codemie.enterprise.litellm.dependencies.get_litellm_service_or_none", return_value=mock_service
            ):
                from codemie.enterprise.litellm.models import get_user_allowed_models

                result = get_user_allowed_models(user_id="test-user", user_applications=["app1"])

                # Should only have 2 assigned models (gpt-3.5-turbo filtered out)
                assert len(result.chat_models) == 2
                model_names = {m.base_name for m in result.chat_models}
                assert "azure/gpt-4" in model_names
                assert "bedrock/claude-3-5-sonnet" in model_names
                assert "azure/gpt-3.5-turbo" not in model_names

    @staticmethod
    def _allowed_models(raw_models, key_info, *, available_error=None):
        from codemie.rest_api.models.settings import LiteLLMCredentials

        mock_credentials = LiteLLMCredentials(api_key="sk-user-key", url="http://localhost:4000")
        mock_service = MagicMock()
        if available_error is not None:
            mock_service.get_available_models.side_effect = available_error
        else:
            mock_service.get_available_models.return_value = raw_models
        mock_service.get_key_spending_info.return_value = key_info

        with (
            patch(
                "codemie.enterprise.litellm.credentials.get_personal_litellm_credentials",
                return_value=mock_credentials,
            ),
            patch("codemie.enterprise.litellm.dependencies.get_litellm_service_or_none", return_value=mock_service),
        ):
            from codemie.enterprise.litellm.models import get_user_allowed_models

            return get_user_allowed_models(user_id="test-user", user_applications=["app1"]), mock_service

    RAW = [
        {"model_name": "azure/gpt-4", "model_info": {"mode": "chat", "enabled": True}},
        {"model_name": "bedrock/claude", "model_info": {"mode": "chat", "enabled": True}},
        {"model_name": "azure/embed", "model_info": {"mode": "embedding", "enabled": True}},
    ]

    def test_unrestricted_key_returns_everything_the_proxy_lists(self):
        result, _ = self._allowed_models(self.RAW, {"models": []})

        assert {m.base_name for m in result.chat_models} == {"azure/gpt-4", "bedrock/claude"}
        assert {m.base_name for m in result.embedding_models} == {"azure/embed"}

    def test_all_proxy_models_key_is_unrestricted(self):
        result, _ = self._allowed_models(self.RAW, {"models": ["all-proxy-models"]})

        assert len(result.chat_models) == 2

    def test_wildcard_assignment_matches_model_names(self):
        result, _ = self._allowed_models(self.RAW, {"models": ["azure/*"]})

        assert {m.base_name for m in result.chat_models} == {"azure/gpt-4"}
        assert {m.base_name for m in result.embedding_models} == {"azure/embed"}

    def test_nothing_assigned_among_listed_models_returns_empty_not_none(self):
        result, _ = self._allowed_models(self.RAW, {"models": ["gemini/pro"]})

        assert result is not None
        assert result.chat_models == []
        assert result.embedding_models == []

    def test_models_fetch_failure_returns_empty_not_none(self):
        result, _ = self._allowed_models(None, {"models": ["azure/gpt-4"]}, available_error=RuntimeError("boom"))

        assert result is not None
        assert result.chat_models == []

    def test_key_info_lookup_failure_returns_empty_not_none(self):
        result, _ = self._allowed_models(self.RAW, None)

        assert result is not None
        assert result.chat_models == []

    def test_proxy_already_filtered_list_is_kept_as_is(self):
        raw = [self.RAW[0]]
        result, _ = self._allowed_models(raw, {"models": ["azure/gpt-4", "bedrock/claude"]})

        assert [m.base_name for m in result.chat_models] == ["azure/gpt-4"]

    def test_no_credentials_returns_none_so_callers_apply_defaults(self):
        with patch("codemie.enterprise.litellm.credentials.get_personal_litellm_credentials", return_value=None):
            from codemie.enterprise.litellm.models import get_user_allowed_models

            assert get_user_allowed_models(user_id="test-user", user_applications=["app1"]) is None

    def test_second_call_is_served_from_cache(self):
        result1, first_service = self._allowed_models(self.RAW, {"models": ["azure/gpt-4"]})
        result2, second_service = self._allowed_models(self.RAW, {"models": ["azure/gpt-4"]})

        assert [m.base_name for m in result1.chat_models] == [m.base_name for m in result2.chat_models]
        first_service.get_available_models.assert_called_once()
        second_service.get_available_models.assert_not_called()
        second_service.get_key_spending_info.assert_not_called()
