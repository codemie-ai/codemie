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

"""Tests for LiteLLM LLM factory (codemie.enterprise.litellm.llm_factory)."""

import pytest

from unittest.mock import MagicMock, patch

from codemie.service.budget.budget_enums import BudgetCategory as _CoreBudgetCategory


class TestGenerateLiteLLMHeadersFromContext:
    """Test generate_litellm_headers_from_context() function."""

    def test_returns_default_when_no_context(self):
        """Test returns default tag when context is None."""
        from codemie.configs.config import config

        with patch.object(config, "LITE_LLM_TAGS_HEADER_VALUE", "default-tag"):
            from codemie.enterprise.litellm.llm_factory import generate_litellm_headers_from_context

            result = generate_litellm_headers_from_context(None)

            assert result == {"x-litellm-tags": "default-tag"}

    def test_returns_project_name_when_in_allowed_list(self):
        """Test returns project name when it's in allowed list."""
        from codemie.configs.config import config
        from codemie.rest_api.models.settings import LiteLLMContext, LiteLLMCredentials

        context = LiteLLMContext(
            credentials=LiteLLMCredentials(api_key="test", url="http://test"),
            current_project="project-1",
        )

        with patch.object(config, "LITE_LLM_PROJECTS_TO_TAGS_LIST", "project-1,project-2"):
            with patch.object(config, "LITE_LLM_TAGS_HEADER_VALUE", "default"):
                from codemie.enterprise.litellm.llm_factory import generate_litellm_headers_from_context

                result = generate_litellm_headers_from_context(context)

                assert result == {"x-litellm-tags": "project-1"}

    def test_returns_default_when_project_not_in_allowed_list(self):
        """Test returns default when project not in allowed list."""
        from codemie.configs.config import config
        from codemie.rest_api.models.settings import LiteLLMContext, LiteLLMCredentials

        context = LiteLLMContext(
            credentials=LiteLLMCredentials(api_key="test", url="http://test"),
            current_project="project-3",
        )

        with patch.object(config, "LITE_LLM_PROJECTS_TO_TAGS_LIST", "project-1,project-2"):
            with patch.object(config, "LITE_LLM_TAGS_HEADER_VALUE", "default"):
                from codemie.enterprise.litellm.llm_factory import generate_litellm_headers_from_context

                result = generate_litellm_headers_from_context(context)

                assert result == {"x-litellm-tags": "default"}

    def test_no_codemie_tagging_headers_in_litellm_path(self):
        """_generate_litellm_headers must produce x-litellm-tags but not X-CodeMie-* tags."""
        from codemie.configs.config import config
        from codemie.rest_api.models.settings import LiteLLMContext, LiteLLMCredentials
        from codemie.enterprise.litellm.llm_factory import _generate_litellm_headers

        ctx = LiteLLMContext(
            credentials=LiteLLMCredentials(api_key="k", url="http://test"),
            current_project="test-project",
        )
        mock_model = MagicMock()
        mock_model.configuration = None

        with (
            patch.object(config, "LITE_LLM_TAGS_HEADER_VALUE", "default"),
            patch.object(config, "LITE_LLM_PROJECTS_TO_TAGS_LIST", ""),
        ):
            headers = _generate_litellm_headers(mock_model, ctx)

        assert "x-litellm-tags" in headers
        assert "X-CodeMie-Version" not in headers
        assert "X-CodeMie-Project" not in headers


class TestBuildChatModelBaseArgs:
    """EPMCDME-15208: temperature is omitted when None."""

    @staticmethod
    def _build(temperature):
        from codemie.enterprise.litellm.llm_factory import _build_chat_model_base_args

        details = MagicMock()
        details.api_version = None
        details.base_name = "gpt-4"
        return _build_chat_model_base_args(
            llm_model_details=details, creds=None, temperature=temperature, top_p=None, streaming=True
        )

    def test_omits_temperature_when_none(self):
        assert "temperature" not in self._build(None)

    def test_keeps_temperature_when_set(self):
        assert self._build(0.3)["temperature"] == 0.3


class TestSerializedRequestTemperature:
    """EPMCDME-15208: the request payload built by LiteLLMChatOpenAI carries no temperature when cleared."""

    @staticmethod
    def _model(**extra):
        from codemie.enterprise.litellm.llm_factory import LiteLLMChatOpenAI

        return LiteLLMChatOpenAI(
            llm_model_details=MagicMock(),
            azure_endpoint="https://example.invalid",
            openai_api_key="test-key",
            openai_api_version="2024-02-01",
            deployment_name="deployment",
            model_name="gpt-4o",
            **extra,
        )

    def test_default_params_have_no_temperature_when_cleared(self):
        assert "temperature" not in self._model()._default_params

    def test_default_params_carry_temperature_when_set(self):
        assert self._model(temperature=0.3)._default_params["temperature"] == 0.3


class TestFilterLiteLLMParams:
    """EPMCDME-15208: unsupported temperature is dropped, not forced to 1."""

    @staticmethod
    def _filter(supports_temperature):
        from codemie.enterprise.litellm.llm_factory import _filter_litellm_params

        details = MagicMock()
        details.features.temperature = supports_temperature
        details.features.parallel_tool_calls = True
        details.features.streaming = True
        details.features.max_tokens = True
        details.features.top_p = True
        return _filter_litellm_params({"temperature": 0.3, "streaming": True}, details)

    def test_drops_temperature_when_unsupported(self):
        assert "temperature" not in self._filter(False)

    def test_keeps_temperature_when_supported(self):
        assert self._filter(True)["temperature"] == 0.3


class TestCreateLiteLLMChatModel:
    """Test create_litellm_chat_model() function."""

    def test_checks_budget_when_no_credentials(self):
        """Test checks user budget when user doesn't have own credentials."""
        from codemie.configs.config import config

        mock_model_details = MagicMock()
        mock_model_details.base_name = "gpt-4"
        mock_model_details.configuration = None
        mock_model_details.features.streaming = True
        mock_model_details.features.temperature = True
        mock_model_details.features.parallel_tool_calls = True
        mock_model_details.features.max_tokens = True
        mock_model_details.features.top_p = True
        mock_model_details.api_version = None

        with patch.object(config, "LITE_LLM_URL", "http://test:4000"):
            with patch.object(config, "LITE_LLM_APP_KEY", "test-key"):
                with patch.object(config, "OPENAI_API_VERSION", "2025-04-01-preview"):
                    with patch.object(config, "OPENAI_API_TYPE", "azure"):
                        with patch.object(config, "AZURE_OPENAI_MAX_RETRIES", 3):
                            with patch("codemie.enterprise.litellm.llm_factory.LiteLLMChatOpenAI"):
                                with patch(
                                    "codemie.enterprise.litellm.dependencies.check_user_budget"
                                ) as mock_check_budget:
                                    from codemie.enterprise.litellm.llm_factory import create_litellm_chat_model

                                    create_litellm_chat_model(
                                        llm_model_details=mock_model_details,
                                        litellm_context=None,  # No credentials = use budget check
                                        username="test@example.com",
                                    )

                                    # Should have checked budget
                                    mock_check_budget.assert_called_once_with(
                                        username="test@example.com", user_id=None, budget_id="default"
                                    )

    def test_skips_budget_check_when_has_credentials(self):
        """Test skips budget check when user has own credentials."""
        from codemie.configs.config import config
        from codemie.rest_api.models.settings import LiteLLMCredentials, LiteLLMContext

        creds = LiteLLMCredentials(api_key="user-key", url="http://test:4000")
        litellm_context = LiteLLMContext(credentials=creds, current_project="test-project")

        mock_model_details = MagicMock()
        mock_model_details.base_name = "gpt-4"
        mock_model_details.configuration = None
        mock_model_details.features.streaming = True
        mock_model_details.features.temperature = True
        mock_model_details.features.parallel_tool_calls = True
        mock_model_details.features.max_tokens = True
        mock_model_details.features.top_p = True
        mock_model_details.api_version = None

        with patch.object(config, "LITE_LLM_URL", "http://test:4000"):
            with patch.object(config, "OPENAI_API_VERSION", "2025-04-01-preview"):
                with patch.object(config, "OPENAI_API_TYPE", "azure"):
                    with patch.object(config, "AZURE_OPENAI_MAX_RETRIES", 3):
                        with patch.object(config, "LITE_LLM_TAGS_HEADER_VALUE", "default"):
                            with patch.object(config, "LITE_LLM_PROJECTS_TO_TAGS_LIST", ""):
                                with patch("codemie.enterprise.litellm.llm_factory.LiteLLMChatOpenAI"):
                                    with patch(
                                        "codemie.enterprise.litellm.dependencies.check_user_budget"
                                    ) as mock_check_budget:
                                        from codemie.enterprise.litellm.llm_factory import create_litellm_chat_model

                                        create_litellm_chat_model(
                                            llm_model_details=mock_model_details,
                                            litellm_context=litellm_context,  # Has credentials = skip budget check
                                            username="test@example.com",
                                        )

                                        # Should NOT have checked budget
                                        mock_check_budget.assert_not_called()

    def test_skips_customer_header_when_has_personal_credentials(self):
        """Personal-key bypass must not set the customer header even when user_id and project are present."""
        from codemie.configs.config import config
        from codemie.rest_api.models.settings import LiteLLMCredentials, LiteLLMContext

        creds = LiteLLMCredentials(api_key="personal-key", url="http://personal:4000")
        litellm_context = LiteLLMContext(credentials=creds, current_project="test-project")

        mock_model_details = MagicMock()
        mock_model_details.base_name = "gpt-4"
        mock_model_details.configuration = None
        mock_model_details.features.streaming = True
        mock_model_details.features.temperature = True
        mock_model_details.features.parallel_tool_calls = True
        mock_model_details.features.max_tokens = True
        mock_model_details.features.top_p = True
        mock_model_details.api_version = None

        with patch.object(config, "LITE_LLM_URL", "http://test:4000"):
            with patch.object(config, "OPENAI_API_VERSION", "2025-04-01-preview"):
                with patch.object(config, "OPENAI_API_TYPE", "azure"):
                    with patch.object(config, "AZURE_OPENAI_MAX_RETRIES", 3):
                        with patch.object(config, "LITE_LLM_TAGS_HEADER_VALUE", "default"):
                            with patch.object(config, "LITE_LLM_PROJECTS_TO_TAGS_LIST", ""):
                                with patch(
                                    "codemie.enterprise.litellm.llm_factory._resolve_direct_project_budget_runtime"
                                ) as mock_resolver:
                                    mock_resolver.return_value = (
                                        {"x-litellm-customer-id": "project-member-123"},
                                        None,
                                        None,
                                        True,
                                    )
                                    with patch(
                                        "codemie.enterprise.litellm.llm_factory.LiteLLMChatOpenAI"
                                    ) as mock_model_cls:
                                        from codemie.enterprise.litellm.llm_factory import create_litellm_chat_model

                                        create_litellm_chat_model(
                                            llm_model_details=mock_model_details,
                                            litellm_context=litellm_context,
                                            username="test@example.com",
                                            user_id="user-123",
                                        )

                                        mock_resolver.assert_not_called()
                                        call_kwargs = mock_model_cls.call_args.kwargs
                                        assert "model_kwargs" not in call_kwargs
                                        assert "x-litellm-customer-id" not in call_kwargs["default_headers"]

    def test_sets_customer_header_when_no_personal_credentials(self):
        """Member-tracking path sets the customer header to the project runtime member ref."""
        from codemie.configs.config import config
        from codemie.rest_api.models.settings import LiteLLMContext

        # No personal key (credentials=None) but project context present so member-tracking runs
        litellm_context = LiteLLMContext(credentials=None, current_project="test-project")

        mock_model_details = MagicMock()
        mock_model_details.base_name = "gpt-4"
        mock_model_details.configuration = None
        mock_model_details.features.streaming = True
        mock_model_details.features.temperature = True
        mock_model_details.features.parallel_tool_calls = True
        mock_model_details.features.max_tokens = True
        mock_model_details.features.top_p = True
        mock_model_details.api_version = None

        with patch.object(config, "LITE_LLM_URL", "http://test:4000"):
            with patch.object(config, "LITE_LLM_APP_KEY", "test-key"):
                with patch.object(config, "OPENAI_API_VERSION", "2025-04-01-preview"):
                    with patch.object(config, "OPENAI_API_TYPE", "azure"):
                        with patch.object(config, "AZURE_OPENAI_MAX_RETRIES", 3):
                            with patch.object(config, "LITE_LLM_TAGS_HEADER_VALUE", "default"):
                                with patch.object(config, "LITE_LLM_PROJECTS_TO_TAGS_LIST", ""):
                                    with patch(
                                        "codemie.enterprise.litellm.llm_factory._resolve_direct_project_budget_runtime",
                                        return_value=(
                                            {"x-litellm-customer-id": "member-user-123"},
                                            None,
                                            None,
                                            True,
                                            _CoreBudgetCategory.PLATFORM,
                                        ),
                                    ):
                                        with patch(
                                            "codemie.enterprise.litellm.llm_factory.LiteLLMChatOpenAI"
                                        ) as mock_model_cls:
                                            from codemie.enterprise.litellm.llm_factory import create_litellm_chat_model

                                            create_litellm_chat_model(
                                                llm_model_details=mock_model_details,
                                                litellm_context=litellm_context,
                                                username="test@example.com",
                                                user_id="user-123",
                                            )

                                            call_kwargs = mock_model_cls.call_args.kwargs
                                            assert "model_kwargs" not in call_kwargs
                                            assert call_kwargs["default_headers"]["x-litellm-customer-id"] == (
                                                "member-user-123"
                                            )


class TestLiteLLMEffortParameter:
    """Test effort threading, clamping, and silent-drop through create_litellm_chat_model()."""

    def _build_model_details(self, effort_feature):
        mock_model_details = MagicMock()
        mock_model_details.base_name = "gpt-4"
        mock_model_details.configuration = None
        mock_model_details.features.streaming = True
        mock_model_details.features.temperature = True
        mock_model_details.features.parallel_tool_calls = True
        mock_model_details.features.max_tokens = True
        mock_model_details.features.top_p = True
        mock_model_details.features.effort = effort_feature
        mock_model_details.api_version = None
        return mock_model_details

    def _create_with_effort(self, mock_model_details, effort, mock_model_cls):
        from codemie.configs.config import config
        from codemie.enterprise.litellm.llm_factory import create_litellm_chat_model

        with patch.object(config, "LITE_LLM_URL", "http://test:4000"):
            with patch.object(config, "LITE_LLM_APP_KEY", "test-key"):
                with patch.object(config, "OPENAI_API_VERSION", "2025-04-01-preview"):
                    with patch.object(config, "OPENAI_API_TYPE", "azure"):
                        with patch.object(config, "AZURE_OPENAI_MAX_RETRIES", 3):
                            with patch("codemie.enterprise.litellm.llm_factory.LiteLLMChatOpenAI", mock_model_cls):
                                with patch("codemie.enterprise.litellm.dependencies.check_user_budget"):
                                    create_litellm_chat_model(
                                        llm_model_details=mock_model_details,
                                        litellm_context=None,
                                        username="test@example.com",
                                        effort=effort,
                                    )

    def test_over_ceiling_effort_clamps_down(self):
        """A requested effort above the model's declared ceiling clamps to the nearest
        declared level, not raised, not passed through raw."""
        mock_model_details = self._build_model_details(["low", "medium", "high", "max"])
        mock_model_cls = MagicMock()

        self._create_with_effort(mock_model_details, "xhigh", mock_model_cls)

        call_kwargs = mock_model_cls.call_args.kwargs
        assert call_kwargs["reasoning_effort"] == "high"

    def test_effort_within_ceiling_passes_through(self):
        mock_model_details = self._build_model_details(["low", "medium", "high", "max"])
        mock_model_cls = MagicMock()

        self._create_with_effort(mock_model_details, "max", mock_model_cls)

        call_kwargs = mock_model_cls.call_args.kwargs
        assert call_kwargs["reasoning_effort"] == "max"

    def test_unsupported_effort_dropped_silently(self):
        """A model with no declared effort levels drops any requested effort — no key at
        all in the final kwargs, no error raised."""
        mock_model_details = self._build_model_details(None)
        mock_model_cls = MagicMock()

        self._create_with_effort(mock_model_details, "high", mock_model_cls)

        call_kwargs = mock_model_cls.call_args.kwargs
        assert "reasoning_effort" not in call_kwargs


class TestGetLiteLLMChatModel:
    """Test get_litellm_chat_model() wrapper function."""

    def test_returns_none_when_litellm_not_enabled(self):
        """Test returns None when LiteLLM not enabled."""

        mock_model_details = MagicMock()

        with patch("codemie.enterprise.litellm.dependencies.is_litellm_enabled", return_value=False):
            from codemie.enterprise.litellm.llm_factory import get_litellm_chat_model

            result = get_litellm_chat_model(
                llm_model_details=mock_model_details,
                litellm_context=None,
                username="test@example.com",
            )

            assert result is None

    def test_calls_create_function_when_enabled(self):
        """Test calls create_litellm_chat_model when enabled and proxy mode is lite_llm."""
        from codemie.configs.config import config

        mock_model = MagicMock()
        mock_model_details = MagicMock()

        with patch("codemie.enterprise.litellm.dependencies.is_litellm_enabled", return_value=True):
            with patch.object(config, "LLM_PROXY_MODE", "lite_llm"):
                with patch(
                    "codemie.enterprise.litellm.llm_factory.create_litellm_chat_model", return_value=mock_model
                ) as mock_create:
                    from codemie.enterprise.litellm.llm_factory import get_litellm_chat_model

                    result = get_litellm_chat_model(
                        llm_model_details=mock_model_details,
                        litellm_context=None,
                        username="test@example.com",
                    )

                    assert result is mock_model
                    mock_create.assert_called_once()


class TestCreateLiteLLMEmbeddingModel:
    """Test create_litellm_embedding_model() function."""

    def test_checks_budget_for_embedding_model(self):
        """Test checks user budget for embedding model when no credentials."""
        from codemie.configs.config import config

        mock_model_details = MagicMock()
        mock_model_details.base_name = "text-embedding-ada-002"
        mock_model_details.configuration = None

        with patch.object(config, "LITE_LLM_URL", "http://test:4000"):
            with patch.object(config, "LITE_LLM_APP_KEY", "test-key"):
                with patch.object(config, "OPENAI_API_TYPE", "azure"):
                    with patch.object(config, "OPENAI_API_VERSION", "2025-04-01-preview"):
                        with patch.object(config, "LITE_LLM_TAGS_HEADER_VALUE", "default"):
                            with patch.object(config, "LITE_LLM_PROJECTS_TO_TAGS_LIST", ""):
                                with patch("langchain_openai.AzureOpenAIEmbeddings"):
                                    with patch(
                                        "codemie.enterprise.litellm.dependencies.check_user_budget"
                                    ) as mock_check_budget:
                                        from codemie.enterprise.litellm.llm_factory import (
                                            create_litellm_embedding_model,
                                        )

                                        create_litellm_embedding_model(
                                            embedding_model="text-embedding-ada-002",
                                            llm_model_details=mock_model_details,
                                            litellm_context=None,  # No credentials = use budget check
                                            username="test@example.com",
                                        )

                                        # Should have checked budget
                                        mock_check_budget.assert_called_once_with(
                                            username="test@example.com", user_id=None, budget_id="default"
                                        )

    def test_embedding_model_receives_customer_header(self):
        from codemie.configs.config import config

        mock_model_details = MagicMock()
        mock_model_details.base_name = "text-embedding-ada-002"
        mock_model_details.configuration = None

        with (
            patch.object(config, "LITE_LLM_URL", "http://test:4000"),
            patch.object(config, "LITE_LLM_APP_KEY", "test-key"),
            patch.object(config, "OPENAI_API_TYPE", "azure"),
            patch.object(config, "OPENAI_API_VERSION", "2025-04-01-preview"),
            patch.object(config, "LITE_LLM_TAGS_HEADER_VALUE", "default"),
            patch.object(config, "LITE_LLM_PROJECTS_TO_TAGS_LIST", ""),
            patch("codemie.enterprise.litellm.llm_factory.LiteLLMAzureOpenAIEmbeddings") as mock_embeddings_cls,
            patch("codemie.enterprise.litellm.dependencies.check_user_budget"),
            patch("codemie.enterprise.litellm.llm_factory._get_direct_request_category_budget_id", return_value=None),
            patch("codemie.enterprise.litellm.llm_factory._mirror_budget_assignment"),
        ):
            from codemie.enterprise.litellm.llm_factory import create_litellm_embedding_model

            create_litellm_embedding_model(
                embedding_model="text-embedding-ada-002",
                llm_model_details=mock_model_details,
                litellm_context=None,
                username="test@example.com",
                user_id="uid-1",
            )

        call_kwargs = mock_embeddings_cls.call_args.kwargs
        assert "model_kwargs" not in call_kwargs
        assert call_kwargs["default_headers"]["x-litellm-customer-id"] == "test@example.com"


class TestEmbeddingRequestTimeout:
    """Embedding requests through the LiteLLM proxy are bounded by DATASOURCE_REQUEST_TIMEOUT_SECONDS."""

    def test_embedding_params_carry_configured_request_timeout(self):
        from codemie.configs.config import config
        from codemie.enterprise.litellm.llm_factory import _build_embedding_model_params

        with patch.object(config, "DATASOURCE_REQUEST_TIMEOUT_SECONDS", 321):
            params = _build_embedding_model_params(embedding_model="text-embedding-ada-002", creds=None)

        assert params["request_timeout"] == 321
        assert params["max_retries"] == 10

    def test_built_embeddings_client_uses_configured_request_timeout(self):
        from codemie.configs.config import config
        from codemie.enterprise.litellm.llm_factory import (
            LiteLLMAzureOpenAIEmbeddings,
            _build_embedding_model_params,
        )

        with patch.object(config, "DATASOURCE_REQUEST_TIMEOUT_SECONDS", 321):
            params = _build_embedding_model_params(embedding_model="text-embedding-ada-002", creds=None)
            embeddings = LiteLLMAzureOpenAIEmbeddings(**params)

        assert embeddings.client._real._client.timeout == 321


class TestResolveDirectProjectBudgetRuntime:
    """Test _resolve_direct_project_budget_runtime() direct budget path behavior."""

    def test_project_platform_only_suppresses_global_premium_selection(self):
        from codemie.service.budget.budget_enums import BudgetCategory as CoreBudgetCategory
        from codemie.enterprise.litellm.llm_factory import DirectBudgetAvailability, _resolve_direct_budget_category

        availability = DirectBudgetAvailability(
            user_budget_ids={
                CoreBudgetCategory.PLATFORM.value: None,
                CoreBudgetCategory.PREMIUM_MODELS.value: None,
            },
            project_scopes={CoreBudgetCategory.PLATFORM},
        )

        with patch(
            "codemie.enterprise.litellm.dependencies.get_premium_username",
            return_value="user@example.com_codemie_premium_models",
        ):
            with patch(
                "codemie.enterprise.litellm.dependencies.get_category_budget_id",
                return_value="global-premium-budget",
            ):
                category = _resolve_direct_budget_category(
                    username="user@example.com",
                    llm_model="claude-opus-4-6-20260205",
                    availability=availability,
                )

        assert category == CoreBudgetCategory.PLATFORM

    def test_project_premium_scope_selects_premium_category(self):
        from codemie.service.budget.budget_enums import BudgetCategory as CoreBudgetCategory
        from codemie.enterprise.litellm.llm_factory import DirectBudgetAvailability, _resolve_direct_budget_category

        availability = DirectBudgetAvailability(
            user_budget_ids={
                CoreBudgetCategory.PLATFORM.value: None,
                CoreBudgetCategory.PREMIUM_MODELS.value: None,
            },
            project_scopes={CoreBudgetCategory.PLATFORM, CoreBudgetCategory.PREMIUM_MODELS},
        )

        with patch(
            "codemie.enterprise.litellm.dependencies.get_premium_username",
            return_value="user@example.com_codemie_premium_models",
        ):
            category = _resolve_direct_budget_category(
                username="user@example.com",
                llm_model="claude-opus-4-6-20260205",
                availability=availability,
            )

        assert category == CoreBudgetCategory.PREMIUM_MODELS

    def test_project_scope_probe_uses_resolution_cache_when_warm(self):
        from codemie.service.budget.budget_enums import BudgetCategory as CoreBudgetCategory
        from codemie.service.budget.budget_resolution_service import (
            BudgetScope,
            ResolvedBudgetContext,
            _resolution_cache,
            clear_budget_resolution_cache,
        )
        from codemie.enterprise.litellm.llm_factory import _probe_direct_project_budget_scopes

        clear_budget_resolution_cache()
        _resolution_cache[("project-1", CoreBudgetCategory.PLATFORM.value, "user-1")] = ResolvedBudgetContext(
            scope=BudgetScope.PROJECT,
            project_name="project-1",
            budget_category=CoreBudgetCategory.PLATFORM,
            budget_id="platform-budget",
        )
        _resolution_cache[("project-1", CoreBudgetCategory.CLI.value, "user-1")] = None
        _resolution_cache[("project-1", CoreBudgetCategory.PREMIUM_MODELS.value, "user-1")] = None

        with patch("codemie.clients.postgres.PostgresClient.get_engine") as mock_get_engine:
            scopes = _probe_direct_project_budget_scopes("project-1", "user-1")

        assert scopes == {CoreBudgetCategory.PLATFORM}
        mock_get_engine.assert_not_called()

    def test_calls_sync_before_resolve_and_dispatch_and_returns_provider_runtime(self):
        """Sync helper must run before budget resolve/dispatch and preserve provider values."""
        from codemie.service.budget.budget_enums import BudgetCategory as CoreBudgetCategory
        from codemie.enterprise.litellm.llm_factory import (
            DirectBudgetAvailability,
            _resolve_direct_project_budget_runtime,
        )

        model_details = MagicMock()
        model_details.base_name = "gpt-4.1"

        litellm_context = MagicMock()
        litellm_context.current_project = "project-1"

        resolved = MagicMock()
        provider_result = MagicMock()
        provider_result.headers = {"x-budget-runtime": "true", "x-litellm-customer-id": "runtime-user"}
        provider_result.api_key = "runtime-api-key"
        provider_result.base_url = "https://runtime.example"

        execution_order: list[str] = []

        def _helper_side_effect(**_: str) -> None:
            execution_order.append("sync")

        def _resolve_side_effect(**_: str) -> MagicMock:
            execution_order.append("resolve")
            return resolved

        def _dispatch_side_effect(*args: object, **kwargs: str) -> MagicMock:
            assert args[0] is resolved
            execution_order.append("dispatch")
            return provider_result

        with patch(
            "codemie.enterprise.litellm.llm_factory._resolve_direct_budget_availability",
            return_value=DirectBudgetAvailability(
                user_budget_ids={CoreBudgetCategory.PLATFORM.value: None},
                project_scopes={CoreBudgetCategory.PLATFORM},
            ),
        ):
            with patch(
                "codemie.enterprise.litellm.llm_factory.ensure_project_member_runtime_ready_sync",
                side_effect=_helper_side_effect,
            ) as mock_sync:
                with patch(
                    "codemie.service.budget.budget_resolution_service.budget_resolution_service.resolve_sync",
                    side_effect=_resolve_side_effect,
                ) as mock_resolve:
                    with patch(
                        "codemie.service.budget.budget_resolution_service.budget_resolution_service.dispatch_runtime_sync",
                        side_effect=_dispatch_side_effect,
                    ) as mock_dispatch:
                        result = _resolve_direct_project_budget_runtime(
                            llm_model_details=model_details,
                            litellm_context=litellm_context,
                            user_id="user-1",
                            username="user@example.com",
                        )

        assert execution_order == ["sync", "resolve", "dispatch"]
        assert result == (
            {"x-budget-runtime": "true", "x-litellm-customer-id": "runtime-user"},
            "runtime-api-key",
            "https://runtime.example",
            True,
            _CoreBudgetCategory.PLATFORM,
        )
        mock_sync.assert_called_once_with(
            user_id="user-1",
            username="user@example.com",
            project_name="project-1",
            budget_category=CoreBudgetCategory.PLATFORM,
        )
        mock_resolve.assert_called_once_with(
            user_id="user-1",
            project_name="project-1",
            budget_category=CoreBudgetCategory.PLATFORM,
        )
        mock_dispatch.assert_called_once_with(
            resolved,
            user_id="user-1",
            username="user@example.com",
            model="gpt-4.1",
        )

    def test_helper_failure_bubbles_up(self):
        """Sync helper failures must not be swallowed."""
        from codemie.service.budget.budget_enums import BudgetCategory as CoreBudgetCategory
        from codemie.enterprise.litellm.llm_factory import (
            DirectBudgetAvailability,
            _resolve_direct_project_budget_runtime,
        )

        model_details = MagicMock()
        model_details.base_name = "gpt-4.1"

        litellm_context = MagicMock()
        litellm_context.current_project = "project-1"

        with patch(
            "codemie.enterprise.litellm.llm_factory._resolve_direct_budget_availability",
            return_value=DirectBudgetAvailability(
                user_budget_ids={CoreBudgetCategory.PLATFORM.value: None},
                project_scopes={CoreBudgetCategory.PLATFORM},
            ),
        ):
            with patch(
                "codemie.enterprise.litellm.llm_factory.ensure_project_member_runtime_ready_sync",
                side_effect=RuntimeError("sync failed"),
            ):
                with patch(
                    "codemie.service.budget.budget_resolution_service.budget_resolution_service.resolve_sync"
                ) as mock_resolve:
                    with patch(
                        "codemie.service.budget.budget_resolution_service.budget_resolution_service.dispatch_runtime_sync"
                    ) as mock_dispatch:
                        with pytest.raises(RuntimeError, match="sync failed"):
                            _resolve_direct_project_budget_runtime(
                                llm_model_details=model_details,
                                litellm_context=litellm_context,
                                user_id="user-1",
                                username="user@example.com",
                            )

        mock_resolve.assert_not_called()
        mock_dispatch.assert_not_called()

    @pytest.mark.parametrize("missing_field", ["context", "project", "user_id", "username"])
    def test_early_return_when_required_inputs_missing(self, missing_field: str):
        """Missing context/project/user inputs must keep the existing early return behavior."""
        from codemie.enterprise.litellm.llm_factory import _resolve_direct_project_budget_runtime

        model_details = MagicMock()
        model_details.base_name = "gpt-4.1"

        litellm_context = MagicMock()
        litellm_context.current_project = "project-1"
        user_id: str | None = "user-1"
        username: str | None = "user@example.com"

        if missing_field == "context":
            litellm_context = None
        if missing_field == "project":
            litellm_context.current_project = None
        if missing_field == "user_id":
            user_id = None
        if missing_field == "username":
            username = None

        with patch("codemie.enterprise.litellm.llm_factory.ensure_project_member_runtime_ready_sync") as mock_sync:
            with patch(
                "codemie.service.budget.budget_resolution_service.budget_resolution_service.resolve_sync"
            ) as mock_resolve:
                with patch(
                    "codemie.service.budget.budget_resolution_service.budget_resolution_service.dispatch_runtime_sync"
                ) as mock_dispatch:
                    result = _resolve_direct_project_budget_runtime(
                        llm_model_details=model_details,
                        litellm_context=litellm_context,
                        user_id=user_id,
                        username=username,
                    )

        # The 5th element is the category the routing selected - None where it selected none.
        assert result == ({}, None, None, False, None)
        mock_sync.assert_not_called()
        mock_resolve.assert_not_called()
        mock_dispatch.assert_not_called()

    def test_premium_model_uses_premium_category_when_runtime_budget_assigned(self):
        from codemie.service.budget.budget_enums import BudgetCategory as CoreBudgetCategory
        from codemie.enterprise.litellm.llm_factory import (
            DirectBudgetAvailability,
            _resolve_direct_project_budget_runtime,
        )

        model_details = MagicMock()
        model_details.base_name = "claude-opus-4-6-20260205"

        litellm_context = MagicMock()
        litellm_context.current_project = "project-1"

        resolved = MagicMock()
        provider_result = MagicMock()
        provider_result.headers = {"x-budget-runtime": "true", "x-litellm-customer-id": "premium-runtime-user"}
        provider_result.api_key = "runtime-api-key"
        provider_result.base_url = "https://runtime.example"

        with patch(
            "codemie.enterprise.litellm.llm_factory._resolve_direct_budget_availability",
            return_value=DirectBudgetAvailability(
                user_budget_ids={CoreBudgetCategory.PREMIUM_MODELS.value: "premium-runtime-budget"},
                project_scopes={CoreBudgetCategory.PLATFORM, CoreBudgetCategory.PREMIUM_MODELS},
            ),
        ):
            with patch("codemie.enterprise.litellm.llm_factory.ensure_project_member_runtime_ready_sync") as mock_sync:
                with patch(
                    "codemie.service.budget.budget_resolution_service.budget_resolution_service.resolve_sync",
                    return_value=resolved,
                ) as mock_resolve:
                    with patch(
                        "codemie.service.budget.budget_resolution_service.budget_resolution_service.dispatch_runtime_sync",
                        return_value=provider_result,
                    ) as mock_dispatch:
                        result = _resolve_direct_project_budget_runtime(
                            llm_model_details=model_details,
                            litellm_context=litellm_context,
                            user_id="user-1",
                            username="user@example.com",
                        )

        assert result == (
            {"x-budget-runtime": "true", "x-litellm-customer-id": "premium-runtime-user"},
            "runtime-api-key",
            "https://runtime.example",
            True,
            CoreBudgetCategory.PREMIUM_MODELS,
        )
        mock_sync.assert_called_once_with(
            user_id="user-1",
            username="user@example.com",
            project_name="project-1",
            budget_category=CoreBudgetCategory.PREMIUM_MODELS,
        )
        mock_resolve.assert_called_once_with(
            user_id="user-1",
            project_name="project-1",
            budget_category=CoreBudgetCategory.PREMIUM_MODELS,
        )
        mock_dispatch.assert_called_once_with(
            resolved,
            user_id="user-1",
            username="user@example.com",
            model="claude-opus-4-6-20260205",
        )

    def test_member_tracking_without_customer_header_raises(self):
        from codemie.service.budget.budget_enums import BudgetCategory as CoreBudgetCategory
        from codemie.enterprise.litellm.llm_factory import (
            DirectBudgetAvailability,
            _resolve_direct_project_budget_runtime,
        )

        model_details = MagicMock()
        model_details.base_name = "gpt-4.1"

        litellm_context = MagicMock()
        litellm_context.current_project = "project-1"

        provider_result = MagicMock()
        provider_result.headers = {"x-budget-runtime": "true"}
        provider_result.api_key = "runtime-api-key"
        provider_result.base_url = "https://runtime.example"

        with patch(
            "codemie.enterprise.litellm.llm_factory._resolve_direct_budget_availability",
            return_value=DirectBudgetAvailability(
                user_budget_ids={CoreBudgetCategory.PLATFORM.value: None},
                project_scopes={CoreBudgetCategory.PLATFORM},
            ),
        ):
            with patch("codemie.enterprise.litellm.llm_factory.ensure_project_member_runtime_ready_sync"):
                with patch(
                    "codemie.service.budget.budget_resolution_service.budget_resolution_service.resolve_sync",
                    return_value=MagicMock(),
                ):
                    with patch(
                        "codemie.service.budget.budget_resolution_service.budget_resolution_service.dispatch_runtime_sync",
                        return_value=provider_result,
                    ):
                        with pytest.raises(RuntimeError, match="no runtime user"):
                            _resolve_direct_project_budget_runtime(
                                llm_model_details=model_details,
                                litellm_context=litellm_context,
                                username="user@example.com",
                                user_id="user-1",
                            )

    def test_project_with_no_budget_scopes_early_returns_with_false(self):
        """Project with no budget scopes must return early with has_project_budget_scopes=False
        and skip resolve/dispatch entirely — billing falls through to personal/default budget."""
        from codemie.enterprise.litellm.llm_factory import (
            DirectBudgetAvailability,
            _resolve_direct_project_budget_runtime,
        )

        model_details = MagicMock()
        model_details.base_name = "claude-opus-4"

        litellm_context = MagicMock()
        litellm_context.current_project = "project-without-budgets"

        with patch(
            "codemie.enterprise.litellm.llm_factory._resolve_direct_budget_availability",
            return_value=DirectBudgetAvailability(user_budget_ids={}, project_scopes=set()),
        ):
            with patch("codemie.enterprise.litellm.llm_factory.ensure_project_member_runtime_ready_sync") as mock_sync:
                with patch(
                    "codemie.service.budget.budget_resolution_service.budget_resolution_service.resolve_sync"
                ) as mock_resolve:
                    with patch(
                        "codemie.service.budget.budget_resolution_service.budget_resolution_service.dispatch_runtime_sync"
                    ) as mock_dispatch:
                        result = _resolve_direct_project_budget_runtime(
                            llm_model_details=model_details,
                            litellm_context=litellm_context,
                            user_id="user-1",
                            username="user@example.com",
                        )

        # The 5th element is the category the routing selected - None where it selected none.
        assert result == ({}, None, None, False, None)
        mock_sync.assert_not_called()
        mock_resolve.assert_not_called()
        mock_dispatch.assert_not_called()


class TestLiteLLMChatOpenAI:
    """Test LiteLLMChatOpenAI.with_structured_output behavior."""

    def _make_instance(self):
        from codemie.enterprise.litellm.llm_factory import LiteLLMChatOpenAI

        mock_model_details = MagicMock()
        mock_model_details.base_name = "gpt-4"

        instance = LiteLLMChatOpenAI.__new__(LiteLLMChatOpenAI)
        object.__setattr__(instance, "llm_model_details", mock_model_details)
        return instance

    def test_with_structured_output_forces_function_calling(self):
        """with_structured_output always delegates to parent with method='function_calling'."""
        from pydantic import BaseModel
        from langchain_openai import AzureChatOpenAI

        class OutputSchema(BaseModel):
            answer: str

        instance = self._make_instance()

        with patch.object(AzureChatOpenAI, "with_structured_output") as mock_super:
            instance.with_structured_output(OutputSchema)

        mock_super.assert_called_once_with(OutputSchema, method="function_calling", include_raw=False, strict=None)

    def test_with_structured_output_raises_on_tools_kwarg(self):
        """with_structured_output raises ValueError when 'tools' kwarg is passed."""
        import pytest
        from pydantic import BaseModel

        class OutputSchema(BaseModel):
            answer: str

        instance = self._make_instance()

        with pytest.raises(ValueError, match="tools"):
            instance.with_structured_output(OutputSchema, tools=["some_tool"])

    def test_convert_chunk_injects_litellm_cost(self):
        """_convert_chunk_to_generation_chunk injects cost from streaming usage into generation_info."""
        from langchain_core.messages import AIMessageChunk
        from codemie.enterprise.litellm.llm_factory import LiteLLMChatOpenAI

        instance = self._make_instance()

        # Simulate a final streaming chunk with cost in usage (no choices)
        chunk = {
            "choices": [],
            "usage": {"prompt_tokens": 100, "completion_tokens": 50, "total_tokens": 150, "cost": 0.0042},
        }

        with patch.object(LiteLLMChatOpenAI.__bases__[0], "_convert_chunk_to_generation_chunk") as mock_super:
            from langchain_core.outputs import ChatGenerationChunk

            mock_super.return_value = ChatGenerationChunk(
                message=AIMessageChunk(content=""),
                generation_info=None,
            )
            result = instance._convert_chunk_to_generation_chunk(chunk, AIMessageChunk, {})

        assert result is not None
        assert result.generation_info is not None
        assert result.generation_info.get("litellm_cost") == 0.0042

    @pytest.mark.parametrize(
        "usage_extra, expected_write",
        [
            ({"cache_creation_input_tokens": 1000}, 1000),
            ({"prompt_tokens_details": {"cached_tokens": 9000, "cache_write_tokens": 700}}, 700),
            ({"cache_creation_input_tokens": 1000, "prompt_tokens_details": {"cache_write_tokens": 700}}, 1000),
        ],
    )
    def test_convert_chunk_stashes_cache_write_tokens(self, usage_extra, expected_write):
        """The final usage chunk's cache-write count is stashed next to litellm_cost."""
        from langchain_core.messages import AIMessageChunk
        from langchain_core.outputs import ChatGenerationChunk
        from codemie.enterprise.litellm.llm_factory import LiteLLMChatOpenAI

        instance = self._make_instance()
        chunk = {
            "choices": [],
            "usage": {
                "prompt_tokens": 100,
                "completion_tokens": 50,
                "total_tokens": 150,
                "cost": 0.0042,
                **usage_extra,
            },
        }
        with patch.object(LiteLLMChatOpenAI.__bases__[0], "_convert_chunk_to_generation_chunk") as mock_super:
            mock_super.return_value = ChatGenerationChunk(message=AIMessageChunk(content=""), generation_info=None)
            result = instance._convert_chunk_to_generation_chunk(chunk, AIMessageChunk, {})

        assert result.generation_info["litellm_cost"] == 0.0042
        assert result.generation_info["litellm_cache_write_tokens"] == expected_write

    def test_convert_chunk_stashes_cache_write_without_cost(self):
        """A usage chunk with a write count but no cost still carries the count."""
        from langchain_core.messages import AIMessageChunk
        from langchain_core.outputs import ChatGenerationChunk
        from codemie.enterprise.litellm.llm_factory import LiteLLMChatOpenAI

        instance = self._make_instance()
        chunk = {"choices": [], "usage": {"prompt_tokens": 100, "cache_creation_input_tokens": 40}}
        with patch.object(LiteLLMChatOpenAI.__bases__[0], "_convert_chunk_to_generation_chunk") as mock_super:
            mock_super.return_value = ChatGenerationChunk(message=AIMessageChunk(content=""), generation_info=None)
            result = instance._convert_chunk_to_generation_chunk(chunk, AIMessageChunk, {})

        assert "litellm_cost" not in result.generation_info
        assert result.generation_info["litellm_cache_write_tokens"] == 40

    def test_convert_chunk_no_cache_write_leaves_info_unchanged(self):
        """No write count in usage: no litellm_cache_write_tokens key."""
        from langchain_core.messages import AIMessageChunk
        from langchain_core.outputs import ChatGenerationChunk
        from codemie.enterprise.litellm.llm_factory import LiteLLMChatOpenAI

        instance = self._make_instance()
        chunk = {"choices": [], "usage": {"prompt_tokens": 100, "cost": 0.5, "prompt_tokens_details": None}}
        with patch.object(LiteLLMChatOpenAI.__bases__[0], "_convert_chunk_to_generation_chunk") as mock_super:
            mock_super.return_value = ChatGenerationChunk(message=AIMessageChunk(content=""), generation_info=None)
            result = instance._convert_chunk_to_generation_chunk(chunk, AIMessageChunk, {})

        assert "litellm_cache_write_tokens" not in result.generation_info

    def test_convert_chunk_skips_inject_when_no_cost(self):
        """_convert_chunk_to_generation_chunk does not add litellm_cost when usage has no cost."""
        from langchain_core.messages import AIMessageChunk
        from codemie.enterprise.litellm.llm_factory import LiteLLMChatOpenAI

        instance = self._make_instance()

        chunk = {
            "choices": [],
            "usage": {"prompt_tokens": 100, "completion_tokens": 50, "total_tokens": 150},
        }

        with patch.object(LiteLLMChatOpenAI.__bases__[0], "_convert_chunk_to_generation_chunk") as mock_super:
            from langchain_core.outputs import ChatGenerationChunk

            mock_super.return_value = ChatGenerationChunk(
                message=AIMessageChunk(content=""),
                generation_info=None,
            )
            result = instance._convert_chunk_to_generation_chunk(chunk, AIMessageChunk, {})

        assert result is not None
        assert (result.generation_info or {}).get("litellm_cost") is None


class TestModelConstructionWalksTheAttributionSteps:
    """EPMCDME-16625 AR-1: model construction re-decides the payer for the model it builds; it must try the
    default project before the personal budget, as the attribution walk does."""

    @staticmethod
    def _context(**overrides):
        from codemie.rest_api.models.settings import LiteLLMContext

        values = {
            "credentials": None,
            "current_project": "team-a",
            "principal_email": "u@example.com",
            "personal_project": "u@example.com",
            "budget_candidates": ["team-a", "team-d"],
        }
        values.update(overrides)
        return LiteLLMContext(**values)

    @staticmethod
    def _configure(context, runtime_by_project):
        from codemie.enterprise.litellm.llm_factory import _configure_direct_runtime_overrides

        tried: list[str | None] = []

        def resolve(*, llm_model_details, litellm_context, user_id, username):
            project = litellm_context.current_project
            tried.append(project)
            return runtime_by_project.get(project, ({}, None, None, False, None))

        merged_headers: dict = {}
        with (
            patch("codemie.enterprise.litellm.llm_factory._resolve_direct_project_budget_runtime", side_effect=resolve),
            patch("codemie.enterprise.litellm.llm_factory._try_apply_premium_budget", return_value=False),
            patch("codemie.enterprise.litellm.llm_factory._apply_platform_budget") as platform,
        ):
            category = _configure_direct_runtime_overrides(
                llm_model_details=MagicMock(base_name="gpt-4.1"),
                litellm_context=context,
                username="u",
                user_id="uid-1",
                creds=None,
                merged_headers=merged_headers,
                request_params={},
            )
        return category, tried, platform, merged_headers

    def test_the_default_project_pays_when_the_target_cannot_fund_this_model(self):
        context = self._context()
        default_runtime = ({"x-litellm-customer-id": "member-d"}, "key-d", None, True, _CoreBudgetCategory.PLATFORM)

        category, tried, platform, headers = self._configure(context, {"team-d": default_runtime})

        assert tried == ["team-a", "team-d"]
        assert category == _CoreBudgetCategory.PLATFORM
        platform.assert_not_called()
        assert headers["x-litellm-customer-id"] == "member-d"
        assert context.current_project == "team-d"
        assert context.budget_fallback_from == "team-a"
        assert context.budget_fallback_kind == "default_project"
        # Code review CR-006: the build marks the shared context, so a later unreadable re-decision keeps this payer.
        assert context.budget_outcome_built is True

    def test_a_context_already_on_personal_retries_every_step(self):
        context = self._context(
            current_project="u@example.com", budget_fallback_from="team-a", budget_fallback_kind="personal"
        )
        default_runtime = ({"x-litellm-customer-id": "member-d"}, "key-d", None, True, _CoreBudgetCategory.PLATFORM)

        _category, tried, platform, _headers = self._configure(context, {"team-d": default_runtime})

        assert tried == ["team-a", "team-d"]
        platform.assert_not_called()
        assert context.budget_fallback_kind == "default_project"

    def test_personal_pays_only_after_every_step(self):
        context = self._context()

        _category, tried, platform, _headers = self._configure(context, {})

        assert tried == ["team-a", "team-d"]
        platform.assert_called_once()
        assert context.current_project == "u@example.com"
        assert context.budget_fallback_from == "team-a"
        assert context.budget_fallback_kind == "personal"
        assert context.budget_outcome_built is True

    @staticmethod
    def _spend_project(context):
        from codemie.enterprise.litellm.llm_factory import _spend_attribution_values

        return _spend_attribution_values(
            request_id="req-1",
            user_id="uid-1",
            category=_CoreBudgetCategory.PLATFORM,
            litellm_context=context,
            username="u",
        )["project"]

    def test_the_spend_row_names_the_project_the_member_named_when_personal_pays(self):
        context = self._context(named_project="team-a", routing_project="elsewhere")

        self._configure(context, {})

        assert context.current_project == "u@example.com"
        assert self._spend_project(context) == "team-a"

    def test_the_spend_row_names_no_project_when_none_was_named_and_personal_pays(self):
        context = self._context(
            current_project="u@example.com", budget_candidates=["team-d"], routing_project="elsewhere"
        )

        self._configure(context, {})

        assert context.budget_fallback_from == "team-d"
        assert self._spend_project(context) is None

    def test_the_spend_row_names_the_default_project_when_it_pays(self):
        context = self._context(named_project="team-a")
        default_runtime = ({"x-litellm-customer-id": "member-d"}, "key-d", None, True, _CoreBudgetCategory.PLATFORM)

        self._configure(context, {"team-d": default_runtime})

        assert self._spend_project(context) == "team-d"

    def test_a_restored_personal_payer_still_names_the_project(self):
        from codemie.core.dependecies import build_with_payer, litellm_context, restore_built_payer

        token = litellm_context.set(self._context(named_project="team-a"))
        try:
            _, payer = build_with_payer(lambda: self._configure(litellm_context.get(), {}))
            restore_built_payer(payer)
            assert self._spend_project(litellm_context.get()) == "team-a"
        finally:
            litellm_context.reset(token)

    def test_the_target_paying_records_no_fallback(self):
        context = self._context()
        target_runtime = ({"x-litellm-customer-id": "member-a"}, "key-a", None, True, _CoreBudgetCategory.PLATFORM)

        _category, tried, _platform, _headers = self._configure(context, {"team-a": target_runtime})

        assert tried == ["team-a"]
        assert context.current_project == "team-a"
        assert context.budget_fallback_from is None
        assert context.budget_fallback_kind is None

    def test_an_empty_walk_goes_to_personal_without_probing_the_personal_project(self):
        """Review AR-3: with no target and no default, web charges personal as the CLI does."""
        context = self._context(current_project="u@example.com", budget_candidates=[])

        _category, tried, platform, _headers = self._configure(context, {})

        assert tried == []
        platform.assert_called_once()
        assert context.current_project == "u@example.com"
        assert context.budget_fallback_kind is None


class TestServiceAccountPersonalChargeIsRejected:
    """A service account in a budgeted project is never charged to its personal budget on web."""

    PERSONAL_BUDGET_MESSAGE = "Request blocked: this service account can't use its personal budget."

    @pytest.fixture(autouse=True)
    def storage(self):
        from codemie.service.budget.budget_resolution_service import clear_budget_resolution_cache
        from codemie.service.budget.budget_service import budget_service
        from codemie.service.budget.service_account_budget_guard import clear_service_account_guard_cache

        guard = "codemie.service.budget.service_account_budget_guard"
        clear_budget_resolution_cache()
        clear_service_account_guard_cache()
        with (
            patch("codemie.service.budget.feature_gate.is_budget_enforcement_active", return_value=True),
            patch(f"{guard}._load_personal_charge_blocked_sync", return_value=True) as blocked,
            patch(f"{guard}._load_project_categories_sync", return_value=set()) as categories,
            patch("codemie.service.budget.budget_resolution_service._load_project_budget_rows_sync", return_value={}),
            patch.object(budget_service, "get_all_category_budget_ids_for_request_sync", return_value={}),
            patch("codemie.enterprise.litellm.llm_factory._get_direct_request_category_budget_id", return_value=None),
            patch("codemie.enterprise.litellm.dependencies.check_user_budget", return_value=MagicMock()) as charge,
            patch("codemie.enterprise.litellm.llm_factory._mirror_budget_assignment"),
        ):
            self.blocked = blocked
            self.categories = categories
            self.check_user_budget = charge
            yield
        clear_budget_resolution_cache()
        clear_service_account_guard_cache()

    @staticmethod
    def _context(**overrides):
        from codemie.rest_api.models.settings import LiteLLMContext

        values = {
            "credentials": None,
            "current_project": "team-a",
            "principal_email": "u@example.com",
            "personal_project": "u@example.com",
            "budget_candidates": ["team-a", "team-d"],
            "named_project": "team-a",
        }
        values.update(overrides)
        return LiteLLMContext(**values)

    @staticmethod
    def _configure(context, *, user_id="uid-1", creds=None, model="gpt-4.1"):
        from codemie.enterprise.litellm.llm_factory import _configure_direct_runtime_overrides

        return _configure_direct_runtime_overrides(
            llm_model_details=MagicMock(base_name=model),
            litellm_context=context,
            username="u",
            user_id=user_id,
            creds=creds,
            merged_headers={},
            request_params={},
        )

    def _rejection(self, context, **kwargs):
        from codemie.core.exceptions import ExtendedHTTPException

        with pytest.raises(ExtendedHTTPException) as exc_info:
            self._configure(context, **kwargs)
        return exc_info.value

    def test_named_project_without_a_budget_is_named(self):
        exc = self._rejection(self._context())

        assert (exc.code, exc.message) == (403, "Request blocked: project 'team-a' has no platform-models budget.")
        self.categories.assert_called_once_with("team-a")
        self.check_user_budget.assert_not_called()

    def test_default_project_without_an_allocation_is_named(self):
        from codemie.service.budget.budget_enums import BudgetCategory

        self.categories.return_value = {BudgetCategory.PLATFORM}
        context = self._context(current_project="team-d", budget_candidates=["team-d"], named_project=None)

        exc = self._rejection(context)

        assert (exc.code, exc.message) == (
            403,
            "Request blocked: no allocation in the platform-models budget of default project 'team-d'.",
        )
        self.check_user_budget.assert_not_called()

    @pytest.mark.parametrize(
        "budget_candidates",
        [pytest.param([], id="empty_walk"), pytest.param(None, id="no_recorded_walk")],
    )
    def test_a_personal_default_project_explains_the_personal_budget(self, budget_candidates):
        context = self._context(
            current_project="u@example.com", budget_candidates=budget_candidates, named_project=None
        )

        exc = self._rejection(context)

        assert (exc.code, exc.message, exc.details) == (
            403,
            self.PERSONAL_BUDGET_MESSAGE,
            "Its default project 'u@example.com' is personal. Set a default project with a budget.",
        )
        self.categories.assert_not_called()
        self.check_user_budget.assert_not_called()

    def test_no_context_asks_for_a_default_project(self):
        exc = self._rejection(None)

        assert (exc.code, exc.message, exc.details) == (
            403,
            self.PERSONAL_BUDGET_MESSAGE,
            "Set a default project with a budget.",
        )
        self.categories.assert_not_called()
        self.check_user_budget.assert_not_called()

    def test_premium_model_in_a_platform_only_project_names_the_platform_budget(self):
        from codemie.configs import config
        from codemie.enterprise.litellm.dependencies import is_premium_model
        from codemie.service.budget.budget_enums import BudgetCategory

        self.categories.return_value = {BudgetCategory.PLATFORM}
        is_premium_model.cache_clear()
        try:
            with patch.object(config, "LITELLM_PREMIUM_MODELS_ALIASES", ["claude-opus"]):
                exc = self._rejection(self._context(), model="claude-opus-4")
        finally:
            is_premium_model.cache_clear()

        assert (exc.code, exc.message) == (
            403,
            "Request blocked: no allocation in the platform-models budget of project 'team-a'.",
        )
        self.check_user_budget.assert_not_called()

    def test_blocked_lookup_failure_is_503_without_a_personal_charge(self):
        self.blocked.side_effect = RuntimeError("db down")

        exc = self._rejection(self._context())

        assert (exc.code, exc.message) == (
            503,
            "Request blocked: project budgets could not be verified. Try again later.",
        )
        self.check_user_budget.assert_not_called()

    def test_not_blocked_charges_personal(self):
        self.blocked.return_value = False

        category = self._configure(self._context())

        assert category == _CoreBudgetCategory.PLATFORM
        self.check_user_budget.assert_called_once()
        assert self.check_user_budget.call_args.kwargs["username"] == "u"

    def test_without_a_user_id_personal_is_charged_without_a_lookup(self):
        self._configure(self._context(), user_id=None)

        self.blocked.assert_not_called()
        self.check_user_budget.assert_called_once()

    def test_own_credentials_skip_the_lookup(self):
        from codemie.rest_api.models.settings import LiteLLMCredentials

        creds = LiteLLMCredentials(api_key="personal-key", url="http://litellm:4000")

        self._configure(self._context(credentials=creds), creds=creds)

        self.blocked.assert_not_called()
        self.check_user_budget.assert_not_called()

    def test_a_paying_project_skips_the_lookup(self):
        target_runtime = ({"x-litellm-customer-id": "member-a"}, "key-a", None, True, _CoreBudgetCategory.PLATFORM)

        category, tried, platform, _headers = TestModelConstructionWalksTheAttributionSteps._configure(
            self._context(), {"team-a": target_runtime}
        )

        assert (category, tried) == (_CoreBudgetCategory.PLATFORM, ["team-a"])
        platform.assert_not_called()
        self.blocked.assert_not_called()


class TestDeploymentTagsFollowTheRequestsProject:
    """Review AR-5: tags pick the deployments of the project the request runs for, not of the payer."""

    @staticmethod
    def _tag(**context_values):
        from codemie.configs import config
        from codemie.enterprise.litellm.llm_factory import generate_litellm_headers_from_context
        from codemie.rest_api.models.settings import LiteLLMContext

        context = LiteLLMContext(credentials=None, **context_values)
        with patch.object(config, "LITE_LLM_PROJECTS_TO_TAGS_LIST", "team-a,team-d"):
            return generate_litellm_headers_from_context(context)["x-litellm-tags"]

    def test_routing_project_picks_the_tag(self):
        assert self._tag(current_project="team-d", routing_project="team-a") == "team-a"

    def test_without_a_routing_project_the_current_project_is_used(self):
        assert self._tag(current_project="team-d") == "team-d"


class TestConfigureDirectRuntimeOverrides:
    """Tests for _configure_direct_runtime_overrides — bypass-mode customer header behaviour."""

    def test_global_integration_bypass_does_not_set_customer_header(self):
        """Global LiteLLM integration in bypass mode must NOT set the customer header."""
        from codemie.enterprise.litellm.llm_factory import _configure_direct_runtime_overrides
        from codemie.rest_api.models.settings import LiteLLMContext, LiteLLMCredentials

        creds = LiteLLMCredentials(api_key="global-key", url="http://litellm:4000")
        context = LiteLLMContext(credentials=creds, current_project="test-project")
        request_params: dict = {}
        merged_headers: dict = {}

        with patch("codemie.enterprise.litellm.llm_factory._resolve_direct_project_budget_runtime") as mock_resolve:
            mock_resolve.return_value = ({"x-litellm-customer-id": "member-ref-123"}, None, None, True)

            _configure_direct_runtime_overrides(
                llm_model_details=MagicMock(),
                litellm_context=context,
                username="user@test.com",
                user_id="uid-1",
                creds=creds,
                merged_headers=merged_headers,
                request_params=request_params,
            )

        assert "model_kwargs" not in request_params
        assert merged_headers == {}

    def test_non_global_bypass_does_not_set_customer_header(self):
        """Non-global personal key in bypass mode must NOT set the customer header (EPMCDME-13264)."""
        from codemie.enterprise.litellm.llm_factory import _configure_direct_runtime_overrides
        from codemie.rest_api.models.settings import LiteLLMContext, LiteLLMCredentials

        creds = LiteLLMCredentials(api_key="personal-key", url="http://litellm:4000")
        context = LiteLLMContext(credentials=creds, current_project="test-project")
        request_params: dict = {}
        merged_headers: dict = {}

        with patch("codemie.enterprise.litellm.llm_factory._resolve_direct_project_budget_runtime") as mock_resolve:
            mock_resolve.return_value = ({"x-litellm-customer-id": "member-ref-123"}, None, None, True)

            _configure_direct_runtime_overrides(
                llm_model_details=MagicMock(),
                litellm_context=context,
                username="user@test.com",
                user_id="uid-1",
                creds=creds,
                merged_headers=merged_headers,
                request_params=request_params,
            )

        mock_resolve.assert_not_called()
        assert "model_kwargs" not in request_params
        assert merged_headers == {}

    def test_project_runtime_customer_header_lands_in_merged_headers(self):
        from codemie.enterprise.litellm.llm_factory import _configure_direct_runtime_overrides
        from codemie.rest_api.models.settings import LiteLLMContext

        context = LiteLLMContext(credentials=None, current_project="test-project")
        request_params: dict = {}
        merged_headers: dict = {}

        with patch("codemie.enterprise.litellm.llm_factory._resolve_direct_project_budget_runtime") as mock_resolve:
            mock_resolve.return_value = (
                {"x-litellm-customer-id": "member-ref-123"},
                "runtime-key",
                None,
                True,
                _CoreBudgetCategory.PLATFORM,
            )

            _configure_direct_runtime_overrides(
                llm_model_details=MagicMock(),
                litellm_context=context,
                username="user@test.com",
                user_id="uid-1",
                creds=None,
                merged_headers=merged_headers,
                request_params=request_params,
            )

        assert merged_headers["x-litellm-customer-id"] == "member-ref-123"
        assert request_params["openai_api_key"] == "runtime-key"
        assert "model_kwargs" not in request_params

    @pytest.mark.parametrize("username", [None, "alice@example.com", "", "  "])
    def test_platform_budget_sets_customer_header_to_username_as_is(self, username):
        from codemie.enterprise.litellm.llm_factory import _apply_platform_budget

        request_params: dict = {}
        merged_headers: dict = {}

        with (
            patch("codemie.enterprise.litellm.llm_factory._get_direct_request_category_budget_id", return_value=None),
            patch("codemie.enterprise.litellm.dependencies.get_category_budget_id", return_value="default"),
            patch("codemie.enterprise.litellm.dependencies.check_user_budget", return_value=MagicMock()),
            patch("codemie.enterprise.litellm.llm_factory._mirror_budget_assignment"),
        ):
            _apply_platform_budget(
                llm_model_details=MagicMock(),
                username=username,
                user_id="uid-1",
                request_params=request_params,
                merged_headers=merged_headers,
            )

        assert "model_kwargs" not in request_params
        if username is None:
            assert "x-litellm-customer-id" not in merged_headers
        else:
            assert merged_headers["x-litellm-customer-id"] == username


class TestConfigureDirectRuntimeOverridesPremiumNoProject:
    """Tests for the premium model guard in _configure_direct_runtime_overrides
    when litellm_context.current_project is None (personal agent, no project context).
    """

    @pytest.fixture(autouse=True)
    def clear_caches(self):
        from codemie.enterprise.litellm.dependencies import (
            is_premium_model,
            is_premium_models_enabled,
        )

        is_premium_models_enabled.cache_clear()
        is_premium_model.cache_clear()
        yield
        is_premium_models_enabled.cache_clear()
        is_premium_model.cache_clear()

    def _invoke(self, *, username="alice@example.com", user_id="uid-1"):
        """Call _configure_direct_runtime_overrides with no creds and no project overrides."""
        from codemie.enterprise.litellm.llm_factory import _configure_direct_runtime_overrides

        llm_model_details = MagicMock()
        llm_model_details.base_name = "claude-opus-4"
        request_params: dict = {}
        merged_headers: dict = {}

        with patch(
            "codemie.enterprise.litellm.llm_factory._resolve_direct_project_budget_runtime",
            return_value=({}, None, None, False, None),
        ):
            _configure_direct_runtime_overrides(
                llm_model_details=llm_model_details,
                litellm_context=None,
                username=username,
                user_id=user_id,
                creds=None,
                merged_headers=merged_headers,
                request_params=request_params,
            )
        return request_params, merged_headers

    def test_premium_model_no_project_context_uses_premium_budget(self):
        """Premium model + no project context → check_user_budget called with premium username and premium budget."""
        mock_customer = MagicMock()

        with (
            patch(
                "codemie.enterprise.litellm.dependencies.get_premium_username",
                return_value="alice@example.com_codemie_premium_models",
            ),
            patch(
                "codemie.enterprise.litellm.llm_factory._get_direct_request_category_budget_id",
                return_value=None,
            ),
            patch(
                "codemie.enterprise.litellm.dependencies.get_category_budget_id",
                return_value="default_premium_models",
            ),
            patch(
                "codemie.enterprise.litellm.dependencies.check_user_budget",
                return_value=mock_customer,
            ) as mock_check,
            patch("codemie.enterprise.litellm.llm_factory._mirror_budget_assignment"),
        ):
            params, headers = self._invoke()

        mock_check.assert_called_once_with(
            username="alice@example.com_codemie_premium_models",
            user_id="uid-1",
            budget_id="default_premium_models",
        )
        assert "model_kwargs" not in params
        assert headers["x-litellm-customer-id"] == "alice@example.com_codemie_premium_models"

    def test_non_premium_model_no_project_context_uses_platform_budget(self):
        """Non-premium model → get_premium_username returns None → PLATFORM path unchanged."""
        with (
            patch(
                "codemie.enterprise.litellm.dependencies.get_premium_username",
                return_value=None,
            ),
            patch(
                "codemie.enterprise.litellm.llm_factory._get_direct_request_category_budget_id",
                return_value=None,
            ),
            patch(
                "codemie.enterprise.litellm.dependencies.get_category_budget_id",
                return_value="default",
            ),
            patch("codemie.enterprise.litellm.dependencies.check_user_budget", return_value=MagicMock()),
            patch("codemie.enterprise.litellm.llm_factory._mirror_budget_assignment"),
        ):
            params, headers = self._invoke()

        assert "model_kwargs" not in params
        assert headers["x-litellm-customer-id"] == "alice@example.com"

    def test_premium_model_no_budget_id_anywhere_falls_through_to_platform(self):
        """Premium model but no personal assignment and no default config → falls through to PLATFORM."""

        def category_budget_id(category):
            if category.value == "premium_models":
                return None
            return "default"

        with (
            patch(
                "codemie.enterprise.litellm.dependencies.get_premium_username",
                return_value="alice@example.com_codemie_premium_models",
            ),
            patch(
                "codemie.enterprise.litellm.llm_factory._get_direct_request_category_budget_id",
                return_value=None,
            ),
            patch(
                "codemie.enterprise.litellm.dependencies.get_category_budget_id",
                side_effect=category_budget_id,
            ),
            patch("codemie.enterprise.litellm.dependencies.check_user_budget", return_value=MagicMock()),
            patch("codemie.enterprise.litellm.llm_factory._mirror_budget_assignment"),
        ):
            params, headers = self._invoke()

        assert "model_kwargs" not in params
        assert headers["x-litellm-customer-id"] == "alice@example.com"

    def test_premium_model_personal_assignment_wins_over_default(self):
        """Personal PREMIUM_MODELS assignment present → used instead of default config budget."""
        with (
            patch(
                "codemie.enterprise.litellm.dependencies.get_premium_username",
                return_value="alice@example.com_codemie_premium_models",
            ),
            patch(
                "codemie.enterprise.litellm.llm_factory._get_direct_request_category_budget_id",
                return_value="personal-premium-budget",
            ),
            patch(
                "codemie.enterprise.litellm.dependencies.get_category_budget_id",
                return_value="default_premium_models",
            ),
            patch(
                "codemie.enterprise.litellm.dependencies.check_user_budget",
                return_value=MagicMock(),
            ) as mock_check,
            patch("codemie.enterprise.litellm.llm_factory._mirror_budget_assignment"),
        ):
            self._invoke()

        mock_check.assert_called_once_with(
            username="alice@example.com_codemie_premium_models",
            user_id="uid-1",
            budget_id="personal-premium-budget",
        )

    def test_mirror_budget_assignment_called_with_premium_category(self):
        """Premium model path calls _mirror_budget_assignment with category=PREMIUM_MODELS."""
        from codemie.service.budget.budget_enums import BudgetCategory as CoreBudgetCategory

        with (
            patch(
                "codemie.enterprise.litellm.dependencies.get_premium_username",
                return_value="alice@example.com_codemie_premium_models",
            ),
            patch(
                "codemie.enterprise.litellm.llm_factory._get_direct_request_category_budget_id",
                return_value=None,
            ),
            patch(
                "codemie.enterprise.litellm.dependencies.get_category_budget_id",
                return_value="default_premium_models",
            ),
            patch("codemie.enterprise.litellm.dependencies.check_user_budget", return_value=MagicMock()),
            patch(
                "codemie.enterprise.litellm.llm_factory._mirror_budget_assignment",
            ) as mock_mirror,
        ):
            self._invoke()

        call_kwargs = mock_mirror.call_args.kwargs
        assert call_kwargs["category"] == CoreBudgetCategory.PREMIUM_MODELS
        assert call_kwargs["user_id"] == "uid-1"

    def test_mirror_budget_assignment_receives_the_provisioned_customer(self):
        """The customer `check_user_budget` provisions is what gets mirrored.

        The threshold comparison inside `check_user_budget` was removed (AD-10); the provisioning it
        performs is the part the request path depends on, and this asserts that the customer it hands
        back still reaches the mirror rather than being dropped with the comparison.
        """
        provisioned_customer = MagicMock()

        with (
            patch(
                "codemie.enterprise.litellm.dependencies.get_premium_username",
                return_value="alice@example.com_codemie_premium_models",
            ),
            patch(
                "codemie.enterprise.litellm.llm_factory._get_direct_request_category_budget_id",
                return_value=None,
            ),
            patch(
                "codemie.enterprise.litellm.dependencies.get_category_budget_id",
                return_value="default_premium_models",
            ),
            patch(
                "codemie.enterprise.litellm.dependencies.check_user_budget",
                return_value=provisioned_customer,
            ),
            patch(
                "codemie.enterprise.litellm.llm_factory._mirror_budget_assignment",
            ) as mock_mirror,
        ):
            self._invoke()

        assert mock_mirror.call_args.kwargs["customer"] is provisioned_customer

    def test_premium_model_personal_assignment_enforced_without_default_config(self):
        """Personal PREMIUM_MODELS assignment is enforced even when no default config entry exists."""
        with (
            patch(
                "codemie.enterprise.litellm.dependencies.get_premium_username",
                return_value="alice@example.com_codemie_premium_models",
            ),
            patch(
                "codemie.enterprise.litellm.llm_factory._get_direct_request_category_budget_id",
                return_value="personal-premium-budget",
            ),
            patch(
                "codemie.enterprise.litellm.dependencies.get_category_budget_id",
                return_value=None,
            ),
            patch(
                "codemie.enterprise.litellm.dependencies.check_user_budget",
                return_value=MagicMock(),
            ) as mock_check,
            patch("codemie.enterprise.litellm.llm_factory._mirror_budget_assignment"),
        ):
            params, headers = self._invoke()

        mock_check.assert_called_once_with(
            username="alice@example.com_codemie_premium_models",
            user_id="uid-1",
            budget_id="personal-premium-budget",
        )
        assert "model_kwargs" not in params
        assert headers["x-litellm-customer-id"] == "alice@example.com_codemie_premium_models"


class TestConfigureDirectRuntimeOverridesPremiumWithProjectContext:
    """Tests for premium budget routing when a project context is present.

    Covers two distinct scenarios:
    1. Real project (current_project != username): _try_apply_premium_budget must NOT fire;
       request falls through to project platform budget.
    2. Global-assistant personal context (current_project == username): treated as no real
       project — _try_apply_premium_budget MUST fire, same as the no-project-context case.

    Root cause of original regression (EPMCDME-13794): adding default_premium_models to
    budgets-config.yaml made get_category_budget_id(PREMIUM_MODELS) return a non-None value,
    activating the not availability.project_scopes branch for real projects with empty scopes
    and routing them to the personal premium budget instead of the project platform budget.

    Root cause of second regression (this fix's predecessor): has_project_context was set from
    bool(litellm_context.current_project) without excluding the email-as-project case that
    attribution produces when the charge lands on the personal budget.
    """

    @pytest.fixture(autouse=True)
    def clear_caches(self):
        from codemie.enterprise.litellm.dependencies import (
            is_premium_model,
            is_premium_models_enabled,
        )

        is_premium_models_enabled.cache_clear()
        is_premium_model.cache_clear()
        yield
        is_premium_models_enabled.cache_clear()
        is_premium_model.cache_clear()

    def _make_litellm_context(self, project_name="my-project"):
        from codemie.rest_api.models.settings import LiteLLMContext

        return LiteLLMContext(credentials=None, current_project=project_name)

    def _invoke(
        self,
        *,
        litellm_context,
        username="alice@example.com",
        user_id="uid-1",
        has_project_budget_scopes=True,
    ):
        from codemie.enterprise.litellm.llm_factory import _configure_direct_runtime_overrides

        llm_model_details = MagicMock()
        llm_model_details.base_name = "claude-opus-4"
        request_params: dict = {}
        merged_headers: dict = {}

        with patch(
            "codemie.enterprise.litellm.llm_factory._resolve_direct_project_budget_runtime",
            return_value=({}, None, None, has_project_budget_scopes, None),
        ):
            _configure_direct_runtime_overrides(
                llm_model_details=llm_model_details,
                litellm_context=litellm_context,
                username=username,
                user_id=user_id,
                creds=None,
                merged_headers=merged_headers,
                request_params=request_params,
            )
        return request_params, merged_headers

    def test_personal_project_is_not_a_project_context_when_id_is_the_username(self):
        """CR-004: the personal customer id is the username, while a personal charge names the email project."""
        from codemie.rest_api.models.settings import LiteLLMContext

        context = LiteLLMContext(
            credentials=None, current_project="alice@example.com", personal_project="alice@example.com"
        )
        with patch("codemie.enterprise.litellm.llm_factory._try_apply_premium_budget", return_value=True) as premium:
            self._invoke(litellm_context=context, username="alice")

        assert premium.call_args.kwargs["has_project_context"] is False

    def test_premium_model_project_context_no_scope_uses_platform_budget(self):
        """Regression: project context + premium model + no project premium scope → PLATFORM budget.

        Before the fix, adding default_premium_models to budgets-config.yaml caused
        _try_apply_premium_budget to fire here, routing the request to the personal premium
        budget instead of the project platform budget.
        """

        def category_budget_id(category):
            return {"premium_models": "default_premium_models", "platform": "default_platform"}.get(category.value)

        with (
            patch(
                "codemie.enterprise.litellm.dependencies.get_premium_username",
                return_value="alice@example.com_codemie_premium_models",
            ),
            patch(
                "codemie.enterprise.litellm.llm_factory._get_direct_request_category_budget_id",
                return_value=None,
            ),
            patch(
                "codemie.enterprise.litellm.dependencies.get_category_budget_id",
                side_effect=category_budget_id,
            ),
            patch(
                "codemie.enterprise.litellm.dependencies.check_user_budget",
                return_value=MagicMock(),
            ) as mock_check,
            patch("codemie.enterprise.litellm.llm_factory._mirror_budget_assignment"),
        ):
            params, headers = self._invoke(litellm_context=self._make_litellm_context())

        assert "model_kwargs" not in params
        assert headers["x-litellm-customer-id"] == "alice@example.com"
        mock_check.assert_called_once_with(
            username="alice@example.com",
            user_id="uid-1",
            budget_id="default_platform",
        )

    def test_premium_model_project_no_budget_scopes_uses_personal_premium(self):
        """Project exists but has no budget assignments → personal premium budget must apply.

        When _resolve_direct_project_budget_runtime returns has_project_budget_scopes=False
        (project has no budget scopes at all), the request must fall through to personal premium
        budget — same behaviour as an own assistant with no project context.
        """

        def category_budget_id(category):
            return {"premium_models": "default_premium_models", "platform": "default_platform"}.get(category.value)

        with (
            patch(
                "codemie.enterprise.litellm.dependencies.get_premium_username",
                return_value="alice@example.com_codemie_premium_models",
            ),
            patch(
                "codemie.enterprise.litellm.llm_factory._get_direct_request_category_budget_id",
                return_value=None,
            ),
            patch(
                "codemie.enterprise.litellm.dependencies.get_category_budget_id",
                side_effect=category_budget_id,
            ),
            patch(
                "codemie.enterprise.litellm.dependencies.check_user_budget",
                return_value=MagicMock(),
            ) as mock_check,
            patch("codemie.enterprise.litellm.llm_factory._mirror_budget_assignment"),
        ):
            params, headers = self._invoke(
                litellm_context=self._make_litellm_context(project_name="my-project"),
                has_project_budget_scopes=False,
            )

        assert "model_kwargs" not in params
        assert headers["x-litellm-customer-id"] == "alice@example.com_codemie_premium_models"
        mock_check.assert_called_once_with(
            username="alice@example.com_codemie_premium_models",
            user_id="uid-1",
            budget_id="default_premium_models",
        )

    def test_premium_model_global_assistant_email_as_project_uses_premium_budget(self):
        """Global assistant accessed by non-member: current_project == username.

        Attribution sets current_project = user.email when the personal budget pays
        on a global assistant. This is NOT a real project context — personal premium budget
        must still be enforced, not suppressed by has_project_context guard.
        """

        def category_budget_id(category):
            return {"premium_models": "default_premium_models", "platform": "default_platform"}.get(category.value)

        with (
            patch(
                "codemie.enterprise.litellm.dependencies.get_premium_username",
                return_value="alice@example.com_codemie_premium_models",
            ),
            patch(
                "codemie.enterprise.litellm.llm_factory._get_direct_request_category_budget_id",
                return_value=None,
            ),
            patch(
                "codemie.enterprise.litellm.dependencies.get_category_budget_id",
                side_effect=category_budget_id,
            ),
            patch(
                "codemie.enterprise.litellm.dependencies.check_user_budget",
                return_value=MagicMock(),
            ) as mock_check,
            patch("codemie.enterprise.litellm.llm_factory._mirror_budget_assignment"),
        ):
            # current_project == username: global assistant personal context
            params, headers = self._invoke(
                litellm_context=self._make_litellm_context(project_name="alice@example.com"),
                username="alice@example.com",
            )

        assert "model_kwargs" not in params
        assert headers["x-litellm-customer-id"] == "alice@example.com_codemie_premium_models"
        mock_check.assert_called_once_with(
            username="alice@example.com_codemie_premium_models",
            user_id="uid-1",
            budget_id="default_premium_models",
        )

    def _invoke_with_premium_patches(self, *, current_project, personal_project, username="alice"):
        from codemie.rest_api.models.settings import LiteLLMContext

        def category_budget_id(category):
            return {"premium_models": "default_premium_models", "platform": "default_platform"}.get(category.value)

        context = LiteLLMContext(
            credentials=None,
            current_project=current_project,
            personal_project=personal_project,
        )
        with (
            patch(
                "codemie.enterprise.litellm.dependencies.get_premium_username",
                return_value=f"{username}_codemie_premium_models",
            ),
            patch(
                "codemie.enterprise.litellm.llm_factory._get_direct_request_category_budget_id",
                return_value=None,
            ),
            patch(
                "codemie.enterprise.litellm.dependencies.get_category_budget_id",
                side_effect=category_budget_id,
            ),
            patch(
                "codemie.enterprise.litellm.dependencies.check_user_budget",
                return_value=MagicMock(),
            ),
            patch("codemie.enterprise.litellm.llm_factory._mirror_budget_assignment"),
        ):
            return self._invoke(litellm_context=context, username=username)

    def test_premium_model_personal_project_email_with_username_identity_uses_premium_budget(self):
        params, headers = self._invoke_with_premium_patches(current_project="a@x.com", personal_project="a@x.com")

        assert "model_kwargs" not in params
        assert headers["x-litellm-customer-id"] == "alice_codemie_premium_models"

    def test_premium_model_agent_like_personal_project_context_uses_premium_budget(self):
        params, headers = self._invoke_with_premium_patches(
            current_project="alice@example.com", personal_project="alice@example.com"
        )

        assert "model_kwargs" not in params
        assert headers["x-litellm-customer-id"] == "alice_codemie_premium_models"

    def test_premium_model_project_differing_from_personal_project_is_real_project_context(self):
        params, headers = self._invoke_with_premium_patches(current_project="my-project", personal_project="a@x.com")

        assert "model_kwargs" not in params
        assert headers["x-litellm-customer-id"] == "alice"

    @pytest.mark.parametrize("personal_project", [None, ""])
    def test_premium_model_missing_personal_project_falls_back_to_identity_not_real(self, personal_project):
        params, headers = self._invoke_with_premium_patches(current_project="alice", personal_project=personal_project)

        assert "model_kwargs" not in params
        assert headers["x-litellm-customer-id"] == "alice_codemie_premium_models"

    @pytest.mark.parametrize("personal_project", [None, ""])
    def test_premium_model_missing_personal_project_differing_from_identity_is_real(self, personal_project):
        params, headers = self._invoke_with_premium_patches(
            current_project="my-project", personal_project=personal_project
        )

        assert "model_kwargs" not in params
        assert headers["x-litellm-customer-id"] == "alice"

    def test_premium_model_project_context_personal_assignment_still_uses_platform(self):
        """Project context present + personal PREMIUM_MODELS assignment → personal premium NOT applied."""

        def category_budget_id(category):
            return {"premium_models": "default_premium_models", "platform": "default_platform"}.get(category.value)

        def direct_budget_id(user_id, category):
            # Only the personal premium assignment exists; platform has no personal assignment.
            cat_val = category.value if hasattr(category, "value") else category
            return "personal-premium-budget" if cat_val == "premium_models" else None

        with (
            patch(
                "codemie.enterprise.litellm.dependencies.get_premium_username",
                return_value="alice@example.com_codemie_premium_models",
            ),
            patch(
                "codemie.enterprise.litellm.llm_factory._get_direct_request_category_budget_id",
                side_effect=direct_budget_id,
            ),
            patch(
                "codemie.enterprise.litellm.dependencies.get_category_budget_id",
                side_effect=category_budget_id,
            ),
            patch(
                "codemie.enterprise.litellm.dependencies.check_user_budget",
                return_value=MagicMock(),
            ) as mock_check,
            patch("codemie.enterprise.litellm.llm_factory._mirror_budget_assignment"),
        ):
            params, headers = self._invoke(litellm_context=self._make_litellm_context())

        assert "model_kwargs" not in params
        assert headers["x-litellm-customer-id"] == "alice@example.com"
        mock_check.assert_called_once_with(
            username="alice@example.com",
            user_id="uid-1",
            budget_id="default_platform",
        )


class TestProjectScopeProbeIgnoresInactiveBudgets:
    """The synchronous probe feeds fallback attribution and must match the async batch probe:
    an inactive budget is not a funded scope."""

    def test_probe_sql_filters_inactive_budgets(self):
        from codemie.service.budget.budget_resolution_service import clear_budget_resolution_cache
        from codemie.enterprise.litellm.llm_factory import _probe_direct_project_budget_scopes

        clear_budget_resolution_cache()
        executed: list[str] = []
        session = MagicMock()
        session.__enter__.return_value = session
        session.__exit__.return_value = False

        def execute(stmt, params=None):
            executed.append(str(stmt))
            result = MagicMock()
            result.mappings.return_value.all.return_value = []
            result.fetchall.return_value = []
            result.__iter__ = lambda self: iter([])
            return result

        session.execute.side_effect = execute

        with (
            patch("codemie.clients.postgres.PostgresClient.get_engine"),
            patch("sqlmodel.Session", return_value=session),
        ):
            scopes = _probe_direct_project_budget_scopes("project-1", "user-1")

        assert scopes == set()
        assert executed, "probe did not query the database"
        assert "b.is_active = TRUE" in executed[0]


class TestMaxOutputTokensForwarding:
    """max_output_tokens from model config is forwarded as max_tokens on the LiteLLM path (EPMCDME-15787)."""

    @staticmethod
    def _model_details(max_output_tokens, max_tokens_feature=True, base_name="claude-opus-5-5", claude_family=False):
        details = MagicMock()
        details.base_name = base_name
        details.claude_family = claude_family
        details.configuration = None
        details.api_version = None
        details.max_output_tokens = max_output_tokens
        details.features.streaming = True
        details.features.temperature = True
        details.features.parallel_tool_calls = True
        details.features.max_tokens = max_tokens_feature
        details.features.top_p = True
        return details

    @staticmethod
    def _create(details, forward_enabled=True):
        from codemie.configs.config import config
        from codemie.rest_api.models.settings import LiteLLMContext, LiteLLMCredentials

        context = LiteLLMContext(
            credentials=LiteLLMCredentials(api_key="user-key", url="http://test:4000"),
            current_project="test-project",
        )
        with (
            patch.object(config, "LITE_LLM_URL", "http://test:4000"),
            patch.object(config, "OPENAI_API_VERSION", "2025-04-01-preview"),
            patch.object(config, "OPENAI_API_TYPE", "azure"),
            patch.object(config, "AZURE_OPENAI_MAX_RETRIES", 3),
            patch.object(config, "LITE_LLM_TAGS_HEADER_VALUE", "default"),
            patch.object(config, "LITE_LLM_PROJECTS_TO_TAGS_LIST", ""),
            patch.object(config, "LLM_PROXY_FORWARD_MAX_OUTPUT_TOKENS", forward_enabled, create=False),
            patch("codemie.enterprise.litellm.dependencies.check_user_budget"),
            patch("codemie.enterprise.litellm.llm_factory.LiteLLMChatOpenAI") as mock_model_cls,
        ):
            from codemie.enterprise.litellm.llm_factory import create_litellm_chat_model

            create_litellm_chat_model(
                llm_model_details=details,
                litellm_context=context,
                username="test@example.com",
            )
        return mock_model_cls.call_args.kwargs

    def test_forwards_positive_max_output_tokens(self):
        kwargs = self._create(self._model_details(128000))

        assert kwargs["max_tokens"] == 128000

    @pytest.mark.parametrize("value", [1, 4096, 32000, 64000, 200000, 1000000])
    def test_forwards_any_configured_value_verbatim(self, value):
        kwargs = self._create(self._model_details(value))

        assert kwargs["max_tokens"] == value

    @pytest.mark.parametrize("value", [None, 0, -1, True, "128000"])
    def test_omits_max_tokens_for_unusable_values(self, value):
        kwargs = self._create(self._model_details(value))

        assert "max_tokens" not in kwargs

    def test_omits_max_tokens_for_mock_attribute(self):
        details = self._model_details(None)
        details.max_output_tokens = MagicMock()

        kwargs = self._create(details)

        assert "max_tokens" not in kwargs

    def test_feature_flag_false_sends_none(self):
        kwargs = self._create(self._model_details(128000, max_tokens_feature=False))

        assert kwargs["max_tokens"] is None

    def test_kill_switch_off_omits_max_tokens(self):
        kwargs = self._create(self._model_details(128000), forward_enabled=False)

        assert "max_tokens" not in kwargs

    def _create_logged(self, details, forward_enabled=True):
        with patch("codemie.enterprise.litellm.llm_factory.logger") as mock_logger:
            self._create(details, forward_enabled=forward_enabled)
        return [c.args[0] for c in mock_logger.info.call_args_list if c.args and "llm_output_limit" in c.args[0]]

    @pytest.mark.parametrize(
        ("max_output_tokens", "feature", "forward_enabled", "expected"),
        [
            (128000, True, True, "llm_output_limit model=claude-opus-5-5 max_tokens=128000 source=model_config"),
            (None, True, True, "llm_output_limit model=claude-opus-5-5 max_tokens=unset source=proxy_default"),
            (128000, False, True, "llm_output_limit model=claude-opus-5-5 max_tokens=unset source=disabled_by_feature"),
            (128000, True, False, "llm_output_limit model=claude-opus-5-5 max_tokens=unset source=disabled_by_config"),
        ],
    )
    def test_logs_effective_output_limit(self, max_output_tokens, feature, forward_enabled, expected):
        lines = self._create_logged(
            self._model_details(max_output_tokens, max_tokens_feature=feature), forward_enabled=forward_enabled
        )

        assert lines == [expected]

    @pytest.mark.parametrize("base_name", ["gpt-4o-2024-11-20", "gemini-3-flash"])
    def test_does_not_forward_for_non_claude_models(self, base_name):
        kwargs = self._create(self._model_details(16384, base_name=base_name))

        assert "max_tokens" not in kwargs

    def test_forwards_for_claude_model_behind_alias(self):
        kwargs = self._create(self._model_details(128000, base_name="opus-latest", claude_family=True))

        assert kwargs["max_tokens"] == 128000

    def test_does_not_forward_for_alias_without_claude_family(self):
        kwargs = self._create(self._model_details(128000, base_name="opus-latest", claude_family=False))

        assert "max_tokens" not in kwargs

    @pytest.mark.parametrize(
        ("underlying_model", "expected"),
        [
            ("bedrock/us.anthropic.claude-opus-5-5-v1", 128000),
            ("bedrock/qwen.qwen3-coder-480b-a35b-v1:0", None),
        ],
    )
    def test_alias_from_proxy_catalog_end_to_end(self, underlying_model, expected):
        from codemie.enterprise.litellm.models import map_litellm_to_llm_model

        details = map_litellm_to_llm_model(
            {
                "model_name": "opus-latest",
                "litellm_params": {"model": underlying_model},
                "model_info": {
                    "litellm_provider": "bedrock",
                    "max_output_tokens": 128000,
                    "supported_openai_params": ["max_tokens", "temperature"],
                },
            }
        ).model_copy(update={"default": True})

        kwargs = self._create(details)

        assert kwargs.get("max_tokens") == expected

    def test_ignores_non_bool_claude_family(self):
        details = self._model_details(128000, base_name="opus-latest")
        details.claude_family = MagicMock()

        kwargs = self._create(details)

        assert "max_tokens" not in kwargs

    def test_non_claude_model_logs_proxy_default(self):
        lines = self._create_logged(self._model_details(16384, base_name="gpt-4o-2024-11-20"))

        assert lines == ["llm_output_limit model=gpt-4o-2024-11-20 max_tokens=unset source=proxy_default"]

    @staticmethod
    def _router_from_proxy_catalog(router_name: str = "claude-router-standard"):
        """Map a router and its tiers from raw /model/info entries and store them as the live catalog does,
        returning the stored router entry (EPMCDME-16835)."""
        from pathlib import Path

        from codemie.configs.llm_config import LiteLLMModels, LLMConfig
        from codemie.enterprise.litellm.models import map_litellm_to_llm_model
        from codemie.service.llm_service.llm_service import LLMService

        def tier(name: str, bedrock_id: str, max_output_tokens: int) -> dict:
            return {
                "model_name": name,
                "litellm_params": {"model": f"bedrock/{bedrock_id}"},
                "model_info": {
                    "litellm_provider": "bedrock",
                    "max_output_tokens": max_output_tokens,
                    "supported_openai_params": ["max_tokens", "temperature"],
                },
            }

        router = {
            "model_name": router_name,
            "litellm_params": {"model": "auto_router/complexity_router"},
            "model_info": {
                "supported_openai_params": ["max_tokens", "temperature"],
                "litellm_router": {
                    "tiers": {
                        "simple": {"model": "claude-haiku-5-5"},
                        "medium": {"model": "claude-haiku-5-5"},
                        "complex": {"model": "claude-sonnet-5"},
                        "reasoning": {"model": "claude-sonnet-5"},
                    }
                },
            },
        }
        raw = [
            router,
            # Different tier limits, so only the minimum can produce the asserted max_tokens
            tier("claude-haiku-5-5", "eu.anthropic.claude-haiku-5-5", 64000),
            tier("claude-sonnet-5", "eu.anthropic.claude-sonnet-5", 128000),
        ]
        service = LLMService(
            LLMConfig(yaml_file=Path("tests/service/llm_test_config.yaml"), llm_models=[], embeddings_models=[])
        )
        service.initialize_default_litellm_models(LiteLLMModels(chat_models=[map_litellm_to_llm_model(m) for m in raw]))
        return next(m for m in service.default_litellm_models if m.base_name == router_name)

    def test_router_from_proxy_catalog_forwards_tier_limit_end_to_end(self):
        kwargs = self._create(self._router_from_proxy_catalog())

        assert kwargs["max_tokens"] == 64000

    def test_router_from_proxy_catalog_logs_model_config_source(self):
        lines = self._create_logged(self._router_from_proxy_catalog())

        assert lines == ["llm_output_limit model=claude-router-standard max_tokens=64000 source=model_config"]

    def test_router_alias_without_claude_over_claude_tiers_forwards_tier_limit(self):
        """A router named without "claude" still forwards its derived limit when every tier is Claude."""
        kwargs = self._create(self._router_from_proxy_catalog("router-standard"))

        assert kwargs["max_tokens"] == 64000


class TestFilterLiteLLMParamsMaxTokensForwarding:
    """EPMCDME-14145 criterion 3: confirm max_tokens forwarding through the LiteLLM proxy path."""

    def test_max_tokens_forwarded_unchanged_when_feature_enabled(self):
        from codemie.enterprise.litellm.llm_factory import _filter_litellm_params

        mock_model_details = MagicMock()
        mock_model_details.features.temperature = True
        mock_model_details.features.parallel_tool_calls = True
        mock_model_details.features.streaming = True
        mock_model_details.features.max_tokens = True
        mock_model_details.features.top_p = True

        base_args = {"max_tokens": 4096, "temperature": 0.5}

        filtered = _filter_litellm_params(base_args, mock_model_details)

        assert filtered["max_tokens"] == 4096

    def test_max_tokens_filtered_to_none_when_feature_disabled(self):
        from codemie.enterprise.litellm.llm_factory import _filter_litellm_params

        mock_model_details = MagicMock()
        mock_model_details.features.temperature = True
        mock_model_details.features.parallel_tool_calls = True
        mock_model_details.features.streaming = True
        mock_model_details.features.max_tokens = False
        mock_model_details.features.top_p = True

        base_args = {"max_tokens": 4096, "temperature": 0.5}

        filtered = _filter_litellm_params(base_args, mock_model_details)

        assert filtered["max_tokens"] is None


class TestDefaultProjectFallbackAttribution:
    """EPMCDME-16625: a charge that landed on the default project keeps its fallback record at runtime."""

    @staticmethod
    def _context():
        from codemie.rest_api.models.settings import LiteLLMContext

        return LiteLLMContext(
            credentials=None,
            current_project="team-d",
            personal_project="user@test.com",
            budget_fallback_from="team-a",
            budget_fallback_kind="default_project",
        )

    @staticmethod
    def _configure(context, runtime_result):
        from codemie.enterprise.litellm.llm_factory import _configure_direct_runtime_overrides

        with (
            patch(
                "codemie.enterprise.litellm.llm_factory._resolve_direct_project_budget_runtime",
                return_value=runtime_result,
            ) as resolve,
            patch("codemie.enterprise.litellm.llm_factory._try_apply_premium_budget", return_value=False),
            patch("codemie.enterprise.litellm.llm_factory._apply_platform_budget"),
        ):
            _configure_direct_runtime_overrides(
                llm_model_details=MagicMock(),
                litellm_context=context,
                username="user@test.com",
                user_id="uid-1",
                creds=None,
                merged_headers={},
                request_params={},
            )
        return resolve

    def test_runtime_resolves_the_charged_default_project_not_the_original_target(self):
        context = self._context()

        resolve = self._configure(
            context, ({"x-litellm-customer-id": "member"}, "key", "http://litellm", True, _CoreBudgetCategory.PLATFORM)
        )

        assert resolve.call_args.kwargs["litellm_context"].current_project == "team-d"

    def test_funded_default_project_keeps_fallback_record(self):
        context = self._context()

        self._configure(
            context, ({"x-litellm-customer-id": "member"}, "key", "http://litellm", True, _CoreBudgetCategory.PLATFORM)
        )

        assert context.current_project == "team-d"
        assert context.budget_fallback_from == "team-a"
        assert context.budget_fallback_kind == "default_project"

    def test_default_project_unfunded_at_runtime_falls_to_personal_recorded_from_original_target(self):
        context = self._context()

        self._configure(context, ({}, None, None, False, None))

        assert context.current_project == "user@test.com"
        assert context.budget_fallback_from == "team-a"
        assert context.budget_fallback_kind == "personal"


class TestMixedCasePersonalProject:
    """EPMCDME-16566: the personal project keeps the casing it was created with, which can differ from the email."""

    def test_record_attribution_keeps_mixed_case_personal_project(self):
        from codemie.enterprise.litellm.llm_factory import _record_direct_budget_attribution
        from codemie.rest_api.models.settings import LiteLLMContext

        context = LiteLLMContext(
            credentials=None,
            current_project="Mixed.Case@epam.com",
            personal_project="mixed.case@epam.com",
            budget_fallback_from=None,
        )

        _record_direct_budget_attribution(context, "Mixed.Case@epam.com", project_budget_used=False)

        assert context.current_project == "Mixed.Case@epam.com"
        assert context.budget_fallback_from is None

    def test_runtime_override_treats_mixed_case_personal_project_as_no_project_context(self):
        from codemie.enterprise.litellm.llm_factory import _configure_direct_runtime_overrides
        from codemie.rest_api.models.settings import LiteLLMContext

        context = LiteLLMContext(
            credentials=None,
            current_project="Mixed.Case@epam.com",
            personal_project="mixed.case@epam.com",
            budget_fallback_from=None,
        )

        with (
            patch(
                "codemie.enterprise.litellm.llm_factory._resolve_direct_project_budget_runtime",
                return_value=({}, None, None, True, None),
            ),
            patch("codemie.enterprise.litellm.llm_factory._try_apply_premium_budget", return_value=True) as premium,
            patch("codemie.enterprise.litellm.llm_factory._record_direct_budget_attribution"),
        ):
            _configure_direct_runtime_overrides(
                llm_model_details=MagicMock(base_name="claude-opus-4"),
                litellm_context=context,
                username="mixed.case@epam.com",
                user_id="uid-1",
                creds=None,
                merged_headers={},
                request_params={},
            )

        assert premium.call_args.kwargs["has_project_context"] is False


# Usage exactly as LiteLLM returned it for Claude Sonnet 5 on Bedrock.
_CACHE_WRITE_USAGE = {
    "completion_tokens": 6,
    "prompt_tokens": 5140,
    "total_tokens": 5146,
    "prompt_tokens_details": {
        "cached_tokens": 0,
        "text_tokens": 2,
        "cache_write_tokens": 5138,
        "cache_creation_tokens": 5138,
    },
    "cache_creation_input_tokens": 5138,
    "cache_read_input_tokens": 0,
}
_CACHE_READ_USAGE = {
    "completion_tokens": 6,
    "prompt_tokens": 5141,
    "total_tokens": 5147,
    "prompt_tokens_details": {
        "cached_tokens": 5131,
        "text_tokens": 2,
        "cache_write_tokens": 8,
        "cache_creation_tokens": 8,
    },
    "cache_creation_input_tokens": 8,
    "cache_read_input_tokens": 5131,
}
_NO_DETAILS_USAGE = {"completion_tokens": 1, "prompt_tokens": 8, "total_tokens": 9}


class TestCacheWriteTokens:
    """LiteLLM's cache-write count reaches usage_metadata, which langchain-openai 1.2.1 drops."""

    @staticmethod
    def _model(usage: dict, *, streaming: bool):
        import json

        import httpx

        from codemie.enterprise.litellm.llm_factory import LiteLLMChatOpenAI

        def respond(request: httpx.Request) -> httpx.Response:
            base = {"id": "chatcmpl-1", "created": 1, "model": "claude-sonnet-5", "object": "chat.completion"}
            if not streaming:
                choice = {"index": 0, "message": {"role": "assistant", "content": "ok"}, "finish_reason": "stop"}
                return httpx.Response(200, json={**base, "choices": [choice], "usage": usage})
            content = {"index": 0, "delta": {"role": "assistant", "content": "ok"}, "finish_reason": "stop"}
            chunks = [
                {**base, "object": "chat.completion.chunk", "choices": [content]},
                {**base, "object": "chat.completion.chunk", "choices": [], "usage": usage},
            ]
            body = "".join(f"data: {json.dumps(chunk)}\n\n" for chunk in chunks) + "data: [DONE]\n\n"
            return httpx.Response(200, text=body, headers={"content-type": "text/event-stream"})

        return LiteLLMChatOpenAI(
            llm_model_details=MagicMock(),
            azure_endpoint="https://litellm.invalid",
            openai_api_key="test-key",
            openai_api_version="2024-10-21",
            deployment_name="claude-sonnet-5",
            model_name="claude-sonnet-5",
            streaming=streaming,
            stream_usage=streaming,
            max_retries=0,
            http_client=httpx.Client(transport=httpx.MockTransport(respond)),
        )

    @classmethod
    def _input_details(cls, usage: dict, *, streaming: bool) -> dict:
        return cls._model(usage, streaming=streaming).invoke("hi").usage_metadata["input_token_details"]

    @pytest.mark.parametrize("streaming", [False, True], ids=["non_streamed", "streamed"])
    def test_cache_write_reaches_usage_metadata(self, streaming):
        assert self._input_details(_CACHE_WRITE_USAGE, streaming=streaming) == {
            "cache_read": 0,
            "cache_creation": 5138,
        }

    @pytest.mark.parametrize("streaming", [False, True], ids=["non_streamed", "streamed"])
    def test_cache_read_and_write_both_reach_usage_metadata(self, streaming):
        assert self._input_details(_CACHE_READ_USAGE, streaming=streaming) == {
            "cache_read": 5131,
            "cache_creation": 8,
        }

    @pytest.mark.parametrize("streaming", [False, True], ids=["non_streamed", "streamed"])
    def test_usage_without_prompt_details_gets_no_cache_creation(self, streaming):
        assert self._input_details(_NO_DETAILS_USAGE, streaming=streaming) == {}

    def test_zero_cache_write_is_kept(self):
        usage = {**_CACHE_WRITE_USAGE, "prompt_tokens_details": {"cached_tokens": 0, "cache_write_tokens": 0}}

        assert self._input_details(usage, streaming=False)["cache_creation"] == 0

    @pytest.mark.parametrize("value", [None, "5138", True], ids=["null", "string", "bool"])
    def test_non_integer_cache_write_is_ignored(self, value):
        usage = {**_CACHE_WRITE_USAGE, "prompt_tokens_details": {"cached_tokens": 0, "cache_write_tokens": value}}

        assert "cache_creation" not in self._input_details(usage, streaming=False)

    def test_streamed_cost_is_still_carried(self):
        from langchain_core.messages import HumanMessage

        model = self._model({**_CACHE_WRITE_USAGE, "cost": 0.0144}, streaming=True)

        generation = model.generate([[HumanMessage(content="hi")]]).generations[0][0]

        assert generation.generation_info["litellm_cost"] == 0.0144
        assert generation.message.usage_metadata["input_token_details"]["cache_creation"] == 5138

    def test_existing_cache_creation_is_not_overwritten(self):
        from langchain_core.messages import AIMessage

        from codemie.enterprise.litellm.llm_factory import LiteLLMChatOpenAI

        message = AIMessage(
            content="ok",
            usage_metadata={
                "input_tokens": 5140,
                "output_tokens": 6,
                "total_tokens": 5146,
                "input_token_details": {"cache_read": 0, "cache_creation": 7},
            },
        )

        LiteLLMChatOpenAI._with_cache_creation(message, _CACHE_WRITE_USAGE)

        assert message.usage_metadata["input_token_details"]["cache_creation"] == 7
