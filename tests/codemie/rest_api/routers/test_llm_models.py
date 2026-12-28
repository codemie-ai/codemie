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

import pytest
from fastapi.testclient import TestClient
from unittest.mock import MagicMock, PropertyMock, patch
import sys
from pathlib import Path

from codemie.rest_api.security.user import User
from codemie.configs.llm_config import LlmRouterOption, ModelCategory, ModelStatus

# Add src directory to sys.path
sys.path.append(str(Path(__file__).resolve().parents[3] / 'src'))

from codemie.rest_api.routers.llm_models import router
from codemie.service.llm_service.llm_service import LLMModel
from codemie.rest_api.main import app

# Include the router in the FastAPI app for testing
app.include_router(router)

client = TestClient(app)


@pytest.fixture
def user():
    return User(id="123", username="testuser", name="Test User")


@pytest.fixture(autouse=True)
def override_dependency(user):
    from codemie.rest_api.routers import llm_models as llm_models_router

    app.dependency_overrides[llm_models_router.authenticate] = lambda: user
    yield
    app.dependency_overrides = {}


@pytest.fixture
def mock_llm_service():
    with patch("codemie.rest_api.routers.llm_models.llm_service", autospec=True) as mock:
        mock.get_default_models_by_category.return_value = {}
        yield mock


def test_get_llm_models(mock_llm_service):
    mock_llm_service.get_allowed_chat_models.return_value = [
        LLMModel(base_name="model-a", deployment_name="model-a", enabled=True, label="Model A"),
        LLMModel(base_name="model-b", deployment_name="model-b", enabled=True, label="Model B"),
    ]

    response = client.get("/v1/llm_models")
    assert response.status_code == 200
    assert response.json() == [
        {
            'base_name': 'model-a',
            'default_for_categories': [],
            'default': False,
            'deployment_name': 'model-a',
            'enabled': True,
            'features': {
                'max_tokens': True,
                'parallel_tool_calls': False,
                'streaming': True,
                'system_prompt': True,
                'temperature': True,
                'tools': True,
                'top_p': True,
            },
            'label': 'Model A',
            'supports_image_generation': False,
            'forbidden_for_web': False,
            'switchyard': [],
            'status': 'enabled',
        },
        {
            'base_name': 'model-b',
            'default_for_categories': [],
            'default': False,
            'deployment_name': 'model-b',
            'enabled': True,
            'features': {
                'max_tokens': True,
                'parallel_tool_calls': False,
                'streaming': True,
                'system_prompt': True,
                'temperature': True,
                'tools': True,
                'top_p': True,
            },
            'label': 'Model B',
            'supports_image_generation': False,
            'forbidden_for_web': False,
            'switchyard': [],
            'status': 'enabled',
        },
    ]


def test_get_llm_model_categories(mock_llm_service):
    with patch("codemie.rest_api.routers.llm_models.ModelCategory") as mock_model_category:
        mock_model_category.__iter__ = lambda x: iter([mock_model_category.GLOBAL, mock_model_category.CODE])
        mock_model_category.GLOBAL.value = "global"
        mock_model_category.CODE.value = "code"

        response = client.get("/v1/categories")
        assert response.status_code == 200
        assert response.json() == ["global", "code"]


def test_get_default_models(mock_llm_service):
    models = [
        LLMModel(
            base_name="default-global",
            deployment_name="default-global",
            enabled=True,
            default=True,
            default_for_categories=[ModelCategory.GLOBAL],
        ),
        LLMModel(
            base_name="default-code",
            deployment_name="default-code",
            enabled=True,
            default_for_categories=[ModelCategory.CODE],
        ),
    ]
    mock_llm_service.get_default_models_by_category.return_value = {"global": models[0], "code": models[1]}
    from codemie.rest_api.security.authentication import authenticate

    app.dependency_overrides.pop(authenticate, None)
    route = next(route for route in router.routes if route.path == "/v1/default_models")
    assert authenticate not in [dependency.call for dependency in route.dependant.dependencies]

    response = client.get("/v1/default_models")
    assert response.status_code == 200
    assert "global" in response.json()
    assert "code" in response.json()
    assert response.json()["global"]["base_name"] == "default-global"
    assert response.json()["code"]["base_name"] == "default-code"
    mock_llm_service.get_default_models_by_category.assert_called_once_with()
    mock_llm_service.get_allowed_chat_models.assert_not_called()


def test_global_default_agrees_across_public_endpoints(mock_llm_service, user):
    old = LLMModel(
        base_name="configured", deployment_name="configured", enabled=True, default_for_categories=[ModelCategory.CODE]
    )
    selected = LLMModel(
        base_name="admin-choice",
        deployment_name="admin-choice",
        enabled=True,
        default=True,
        default_for_categories=[ModelCategory.GLOBAL],
    )
    mock_llm_service.get_allowed_chat_models.return_value = [old, selected]
    mock_llm_service.get_allowed_router_options.return_value = []
    mock_llm_service.get_default_models_by_category.return_value = {"global": selected, "code": old}

    catalog = client.get("/v1/llm_models").json()
    defaults = client.get("/v1/default_models").json()
    single = client.get("/v1/default_models/global").json()

    assert [item["base_name"] for item in catalog if item["default"]] == ["admin-choice"]
    assert defaults["global"]["base_name"] == single["base_name"] == "admin-choice"
    assert defaults["code"]["base_name"] == "configured"
    assert client.get("/v1/default_models/code").json()["base_name"] == "configured"
    assert mock_llm_service.get_allowed_router_options.call_count == 3
    assert all(
        call.kwargs == {"include_all": False, "project": None, "user": user, "apply_cohort_limit": True}
        for call in mock_llm_service.get_allowed_router_options.call_args_list
    )


def test_restricted_user_scoped_endpoints_do_not_expose_inaccessible_admin_choice(mock_llm_service, user):
    scoped = LLMModel(
        base_name="allowed",
        deployment_name="allowed",
        enabled=True,
        default=True,
        default_for_categories=[ModelCategory.GLOBAL],
    )
    mock_llm_service.get_allowed_chat_models.return_value = [scoped]
    mock_llm_service.get_allowed_router_options.return_value = []

    assert [item["base_name"] for item in client.get("/v1/llm_models").json()] == ["allowed"]
    assert client.get("/v1/default_models/global").json()["base_name"] == "allowed"
    assert all(call.kwargs["user"] is user for call in mock_llm_service.get_allowed_router_options.call_args_list)


def test_auto_router_can_be_global_default(mock_llm_service):
    mock_llm_service.get_default_models_by_category.return_value = {
        "global": LLMModel(base_name="auto", deployment_name="auto", enabled=True, default=True)
    }
    mock_llm_service.get_allowed_chat_models.return_value = [
        LLMModel(base_name="plain", deployment_name="plain", enabled=True)
    ]
    mock_llm_service.get_allowed_router_options.return_value = [
        LlmRouterOption(
            base_name="auto", router_type="litellm_auto", default=True, default_for_categories=[ModelCategory.GLOBAL]
        )
    ]

    assert [item["base_name"] for item in client.get("/v1/llm_models").json() if item["default"]] == ["auto"]
    assert client.get("/v1/default_models").json()["global"]["base_name"] == "auto"
    assert client.get("/v1/default_models").json()["global"]["deployment_name"] == "auto"
    assert "router_type" not in client.get("/v1/default_models").json()["global"]
    assert client.get("/v1/default_models/global").json()["base_name"] == "auto"


def test_public_defaults_skip_deprecated_code_model_and_router(mock_llm_service):
    mock_llm_service.get_allowed_chat_models.return_value = [
        LLMModel(base_name="fallback", deployment_name="fallback", enabled=True, default=True),
        LLMModel(
            base_name="old-code",
            deployment_name="old-code",
            enabled=True,
            status=ModelStatus.DEPRECATED,
            default_for_categories=[ModelCategory.CODE],
        ),
    ]
    mock_llm_service.get_allowed_router_options.return_value = [
        LlmRouterOption(
            base_name="old-router",
            router_type="litellm_auto",
            status=ModelStatus.DEPRECATED,
            default_for_categories=[ModelCategory.CODE],
        )
    ]
    mock_llm_service.get_default_models_by_category.return_value = {
        "code": mock_llm_service.get_allowed_chat_models.return_value[0]
    }

    assert client.get("/v1/default_models").json()["code"]["base_name"] == "fallback"
    assert client.get("/v1/default_models/code").json()["base_name"] == "fallback"


def test_public_defaults_skip_disabled_include_all_and_return_none_if_no_selectable(mock_llm_service):
    mock_llm_service.get_allowed_chat_models.return_value = [
        LLMModel(
            base_name="disabled",
            deployment_name="disabled",
            enabled=True,
            status=ModelStatus.DISABLED,
            default=True,
            default_for_categories=[ModelCategory.GLOBAL],
        )
    ]
    mock_llm_service.get_allowed_router_options.return_value = []

    assert client.get("/v1/default_models?include_all=true").json() == {}
    assert client.get("/v1/default_models/global?include_all=true").status_code == 404


def test_no_models_preserves_empty_defaults_and_404(mock_llm_service):
    mock_llm_service.get_allowed_chat_models.return_value = []
    mock_llm_service.get_allowed_router_options.return_value = []

    assert client.get("/v1/llm_models").json() == []
    assert client.get("/v1/default_models").json() == {}
    assert client.get("/v1/default_models/global").status_code == 404


def test_get_default_model_for_category(mock_llm_service):
    """Test that get_default_model_for_category returns the correct default model for a category"""
    from codemie.configs.llm_config import ModelCategory

    # Mock the allowed models for the user - include a model with the "code" category as default
    mock_llm_service.get_allowed_chat_models.return_value = [
        LLMModel(
            base_name="general-model",
            deployment_name="general-model",
            enabled=True,
            label="General Model",
            default_for_categories=[],
        ),
        LLMModel(
            base_name="default-code",
            deployment_name="default-code",
            enabled=True,
            label="Default Code",
            default_for_categories=[ModelCategory.CODE],
        ),
    ]

    response = client.get("/v1/default_models/code")
    assert response.status_code == 200
    assert response.json()["base_name"] == "default-code"
    assert response.json()["label"] == "Default Code"


def test_get_default_model_for_category_fallback_to_first(mock_llm_service):
    """Test that get_default_model_for_category falls back to first model if no default for category"""
    # Mock the allowed models without any model having the requested category as default
    mock_llm_service.get_allowed_chat_models.return_value = [
        LLMModel(
            base_name="first-model",
            deployment_name="first-model",
            enabled=True,
            label="First Model",
            default_for_categories=[],
        ),
        LLMModel(
            base_name="second-model",
            deployment_name="second-model",
            enabled=True,
            label="Second Model",
            default_for_categories=[],
        ),
    ]

    response = client.get("/v1/default_models/code")
    assert response.status_code == 200
    # Should return the first model as fallback
    assert response.json()["base_name"] == "first-model"
    assert response.json()["label"] == "First Model"


def test_get_default_model_for_category_no_models(mock_llm_service):
    """Test that get_default_model_for_category returns 404 when user has no accessible models"""
    # Mock empty list of allowed models
    mock_llm_service.get_allowed_chat_models.return_value = []

    response = client.get("/v1/default_models/code")
    assert response.status_code == 404
    assert "No accessible models found" in response.json()["detail"]


def test_get_embeddings_models(mock_llm_service):
    mock_llm_service.get_allowed_embedding_models.return_value = [
        LLMModel(base_name="embedding-a", deployment_name="embedding-a", enabled=True, label="Embedding A"),
        LLMModel(base_name="embedding-b", deployment_name="embedding-b", enabled=True, label="Embedding B"),
    ]

    response = client.get("/v1/embeddings_models")
    assert response.status_code == 200
    assert response.json() == [
        {
            'base_name': 'embedding-a',
            'default_for_categories': [],
            'default': False,
            'deployment_name': 'embedding-a',
            'enabled': True,
            'features': {
                'max_tokens': True,
                'parallel_tool_calls': False,
                'streaming': True,
                'system_prompt': True,
                'temperature': True,
                'tools': True,
                'top_p': True,
            },
            'label': 'Embedding A',
            'supports_image_generation': False,
            'forbidden_for_web': False,
            'switchyard': [],
            'status': 'enabled',
        },
        {
            'base_name': 'embedding-b',
            'default_for_categories': [],
            'default': False,
            'deployment_name': 'embedding-b',
            'enabled': True,
            'features': {
                'max_tokens': True,
                'parallel_tool_calls': False,
                'streaming': True,
                'system_prompt': True,
                'temperature': True,
                'tools': True,
                'top_p': True,
            },
            'label': 'Embedding B',
            'supports_image_generation': False,
            'forbidden_for_web': False,
            'switchyard': [],
            'status': 'enabled',
        },
    ]


def test_get_image_generation_models(mock_llm_service):
    mock_llm_service.get_allowed_image_generation_models.return_value = [
        LLMModel(
            base_name="image-model",
            deployment_name="image-model",
            enabled=True,
            label="Image Model",
            supports_image_generation=True,
        ),
    ]

    response = client.get("/v1/llm_models/image_generation")
    assert response.status_code == 200
    assert response.json() == [
        {
            'base_name': 'image-model',
            'default_for_categories': [],
            'default': False,
            'deployment_name': 'image-model',
            'enabled': True,
            'features': {
                'max_tokens': True,
                'parallel_tool_calls': False,
                'streaming': True,
                'system_prompt': True,
                'temperature': True,
                'tools': True,
                'top_p': True,
            },
            'label': 'Image Model',
            'supports_image_generation': True,
            'forbidden_for_web': False,
            'switchyard': [],
            'status': 'enabled',
        },
    ]


# Tests for include_all parameter
class TestIncludeAllParameter:
    """Tests for include_all query parameter in API endpoints"""

    def test_default_filters_forbidden_models(self, mock_llm_service):
        """Default behavior (include_all=False) should filter out models with forbidden_for_web=True"""
        mock_llm_service.get_allowed_chat_models.return_value = [
            LLMModel(base_name="visible-model", deployment_name="visible-model", enabled=True, forbidden_for_web=False),
        ]

        response = client.get("/v1/llm_models")

        assert response.status_code == 200
        # Verify service was called with include_all=False (default)
        mock_llm_service.get_allowed_chat_models.assert_called_once()
        call_args = mock_llm_service.get_allowed_chat_models.call_args
        assert call_args.kwargs['include_all'] is False

    def test_include_all_true_shows_all_models(self, mock_llm_service):
        """include_all=true should show all models including forbidden ones"""
        mock_llm_service.get_allowed_chat_models.return_value = [
            LLMModel(base_name="visible-model", deployment_name="visible-model", enabled=True, forbidden_for_web=False),
            LLMModel(base_name="hidden-model", deployment_name="hidden-model", enabled=True, forbidden_for_web=True),
        ]

        response = client.get("/v1/llm_models?include_all=true")

        assert response.status_code == 200
        # Verify service was called with include_all=True
        mock_llm_service.get_allowed_chat_models.assert_called_once()
        call_args = mock_llm_service.get_allowed_chat_models.call_args
        assert call_args.kwargs['include_all'] is True

    def test_include_all_false_filters_forbidden_models(self, mock_llm_service):
        """include_all=false should explicitly filter forbidden models"""
        mock_llm_service.get_allowed_chat_models.return_value = []

        response = client.get("/v1/llm_models?include_all=false")

        assert response.status_code == 200
        # Verify service was called with include_all=False
        call_args = mock_llm_service.get_allowed_chat_models.call_args
        assert call_args.kwargs['include_all'] is False

    def test_embeddings_models_respects_include_all(self, mock_llm_service):
        """Embeddings endpoint should also respect include_all parameter"""
        mock_llm_service.get_allowed_embedding_models.return_value = []

        # Test with include_all=true
        response = client.get("/v1/embeddings_models?include_all=true")

        assert response.status_code == 200
        call_args = mock_llm_service.get_allowed_embedding_models.call_args
        assert call_args.kwargs['include_all'] is True

    @pytest.mark.parametrize("query,applied", [("", True), ("?apply_cohort_limit=false", False)])
    def test_cohort_limit_can_be_left_out_of_the_list(self, mock_llm_service, query, applied):
        mock_llm_service.get_allowed_chat_models.return_value = []
        mock_llm_service.get_allowed_router_options.return_value = []
        mock_llm_service.get_user_model_override.return_value = None

        response = client.get(f"/v1/llm_models{query}")

        assert response.status_code == 200
        assert mock_llm_service.get_allowed_chat_models.call_args.kwargs["apply_cohort_limit"] is applied
        assert mock_llm_service.get_allowed_router_options.call_args.kwargs["apply_cohort_limit"] is applied

    def test_image_generation_models_respects_include_all(self, mock_llm_service):
        """Image generation endpoint should also respect include_all parameter."""
        mock_llm_service.get_allowed_image_generation_models.return_value = []

        response = client.get("/v1/llm_models/image_generation?include_all=true")

        assert response.status_code == 200
        call_args = mock_llm_service.get_allowed_image_generation_models.call_args
        assert call_args.kwargs['include_all'] is True

    def test_default_model_respects_include_all(self, mock_llm_service):
        """Default model endpoint should respect include_all parameter"""
        from codemie.configs.llm_config import ModelCategory

        mock_llm_service.get_allowed_chat_models.return_value = [
            LLMModel(
                base_name="default-code",
                deployment_name="default-code",
                enabled=True,
                forbidden_for_web=False,
                default_for_categories=[ModelCategory.CODE],
            ),
        ]

        # Test with include_all=true
        response = client.get("/v1/default_models/code?include_all=true")

        assert response.status_code == 200
        call_args = mock_llm_service.get_allowed_chat_models.call_args
        assert call_args.kwargs['include_all'] is True

    def test_all_category_defaults_keep_public_global_contract(self, mock_llm_service):
        mock_llm_service.get_allowed_chat_models.return_value = []
        mock_llm_service.get_allowed_router_options.return_value = []

        response = client.get("/v1/default_models?include_all=true")

        assert response.status_code == 200
        assert response.json() == {}
        mock_llm_service.get_default_models_by_category.assert_called_once_with()
        mock_llm_service.get_allowed_chat_models.assert_not_called()
        mock_llm_service.get_allowed_router_options.assert_not_called()


def test_llm_models_is_premium_serialization(mock_llm_service):
    """is_premium appears in JSON only when set (response_model_exclude_none)."""
    mock_llm_service.get_allowed_chat_models.return_value = [
        LLMModel(
            base_name="claude-opus-4-1",
            deployment_name="claude-opus-4-1",
            enabled=True,
            label="Claude Opus 4.1",
            is_premium=True,
        ),
        LLMModel(base_name="gpt-4o", deployment_name="gpt-4o", enabled=True, label="GPT-4o"),
    ]

    response = client.get("/v1/llm_models")

    assert response.status_code == 200
    payload = response.json()
    assert payload[0]["is_premium"] is True
    assert "is_premium" not in payload[1]


def test_llm_models_status_serialization(mock_llm_service):
    """status is serialized on GET /v1/llm_models: persisted value and default (enabled)."""
    from codemie.configs.llm_config import ModelStatus

    mock_llm_service.get_allowed_chat_models.return_value = [
        LLMModel(
            base_name="model-a",
            deployment_name="model-a",
            enabled=True,
            label="Model A",
            status=ModelStatus.DEPRECATED,
        ),
        LLMModel(base_name="model-b", deployment_name="model-b", enabled=True, label="Model B"),
    ]

    response = client.get("/v1/llm_models")

    assert response.status_code == 200
    payload = response.json()
    # Explicitly persisted status survives serialization.
    assert payload[0]["status"] == "deprecated"
    # No persisted status falls back to the field default (enabled).
    assert payload[1]["status"] == "enabled"


class TestDefaultModelFromOverrides:
    """The `default` flag follows the user override's default model first, then the project's."""

    @staticmethod
    def _models():
        return [
            LLMModel(base_name="model-a", deployment_name="model-a", enabled=True, label="Model A"),
            LLMModel(base_name="model-b", deployment_name="model-b", enabled=True, label="Model B"),
        ]

    @pytest.fixture
    def project(self):
        from codemie.core.models import Application
        from codemie.rest_api.routers import llm_models as llm_models_router

        project = Application(id="proj-1", name="proj-1", default_model="model-a")
        app.dependency_overrides[llm_models_router.get_project_from_id] = lambda: project
        return project

    @staticmethod
    def _defaults(response):
        return {m["base_name"]: m["default"] for m in response.json()}

    @pytest.fixture(autouse=True)
    def default_projection(self, mock_llm_service):
        """The response projection is a pure helper; keep it real on the mocked service."""
        from codemie.service.llm_service.llm_service import LLMService

        mock_llm_service._global_default_fields.side_effect = LLMService._global_default_fields
        mock_llm_service.get_allowed_router_options.return_value = []

    def test_a_disabled_override_default_falls_back_to_project_default(self, mock_llm_service, project):
        from codemie.configs.llm_config import ModelStatus

        models = self._models()
        models[1].status = ModelStatus.DISABLED
        mock_llm_service.get_allowed_chat_models.return_value = models
        mock_llm_service.get_user_model_override.return_value = type("O", (), {"default_model": "model-b"})()

        response = client.get("/v1/llm_models", params={"project_id": "proj-1"})

        assert response.status_code == 200
        assert self._defaults(response) == {"model-a": True, "model-b": False}

    def test_disabled_override_and_project_defaults_fall_back_to_platform_default(self, mock_llm_service, project):
        from codemie.configs.llm_config import ModelStatus

        models = [
            *self._models(),
            LLMModel(base_name="model-c", deployment_name="model-c", enabled=True, label="Model C", default=True),
        ]
        models[0].status = ModelStatus.DISABLED
        models[1].status = ModelStatus.DISABLED
        mock_llm_service.get_allowed_chat_models.return_value = models
        mock_llm_service.get_user_model_override.return_value = type("O", (), {"default_model": "model-b"})()

        response = client.get("/v1/llm_models", params={"project_id": "proj-1"})

        assert response.status_code == 200
        assert self._defaults(response) == {"model-a": False, "model-b": False, "model-c": True}

    def test_user_override_default_wins_over_project_default(self, mock_llm_service, project):
        mock_llm_service.get_allowed_chat_models.return_value = self._models()
        mock_llm_service.get_user_model_override.return_value = type("O", (), {"default_model": "model-b"})()

        response = client.get("/v1/llm_models", params={"project_id": "proj-1"})

        assert response.status_code == 200
        assert self._defaults(response) == {"model-a": False, "model-b": True}

    def test_project_default_used_without_override(self, mock_llm_service, project):
        mock_llm_service.get_allowed_chat_models.return_value = self._models()
        mock_llm_service.get_user_model_override.return_value = None

        response = client.get("/v1/llm_models", params={"project_id": "proj-1"})

        assert response.status_code == 200
        assert self._defaults(response) == {"model-a": True, "model-b": False}

    def test_override_without_default_falls_back_to_project_default(self, mock_llm_service, project):
        mock_llm_service.get_allowed_chat_models.return_value = self._models()
        mock_llm_service.get_user_model_override.return_value = type("O", (), {"default_model": None})()

        response = client.get("/v1/llm_models", params={"project_id": "proj-1"})

        assert response.status_code == 200
        assert self._defaults(response) == {"model-a": True, "model-b": False}


class TestCohortDefaultInPickers:
    """A cohort-limited user's picker marks the first model in the rule's default order that it offers."""

    PICKER_ACCESS = "codemie.rest_api.routers.llm_models.picker_access"

    @pytest.fixture(autouse=True)
    def default_projection(self, mock_llm_service):
        from codemie.service.llm_service.llm_service import LLMService

        mock_llm_service._global_default_fields.side_effect = LLMService._global_default_fields
        mock_llm_service.get_allowed_router_options.return_value = []
        mock_llm_service.get_user_model_override.return_value = None
        mock_llm_service.get_allowed_chat_models.return_value = [
            LLMModel(base_name="model-a", deployment_name="model-a-dep", enabled=True, default=True),
            LLMModel(base_name="model-b", deployment_name="model-b-dep", enabled=True, status=ModelStatus.DEPRECATED),
            LLMModel(base_name="model-c", deployment_name="model-c-dep", enabled=True),
        ]

    def _access(self, *order):
        return patch(self.PICKER_ACCESS, return_value=MagicMock(default_order=MagicMock(return_value=list(order))))

    @staticmethod
    def _defaults(response):
        assert response.status_code == 200, response.text
        return [m["base_name"] for m in response.json() if m["default"]]

    def test_the_first_offered_and_not_deprecated_name_is_marked(self):
        with self._access("model-x", "model-b", "model-c", "model-a"):
            assert self._defaults(client.get("/v1/llm_models")) == ["model-c"]

    def test_the_default_model_route_returns_the_same_model(self):
        with self._access("model-c"):
            response = client.get("/v1/default_models/global")
        assert response.json()["base_name"] == "model-c"

    def test_the_admin_listing_never_asks_for_the_access(self):
        with self._access("model-c") as picker_access:
            response = client.get("/v1/llm_models", params={"apply_cohort_limit": "false"})
        assert self._defaults(response) == ["model-a"]
        picker_access.assert_not_called()

    def test_without_a_cohort_limit_nothing_changes(self):
        with patch(self.PICKER_ACCESS, return_value=None):
            assert self._defaults(client.get("/v1/llm_models")) == ["model-a"]


class TestProjectWithoutAccess:
    """With userModelOverride off, a project the user has no access to is held to the cohort."""

    @pytest.fixture(autouse=True)
    def cohort_of_model_b(self):
        from codemie.core.models import Application
        from codemie.configs.llm_config import LiteLLMModels
        from codemie.service.llm_service.llm_service import llm_service

        models = [
            LLMModel(base_name=name, deployment_name=name, enabled=True, label=name) for name in ("model-a", "model-b")
        ]
        flags = MagicMock()
        flags.is_feature_enabled.side_effect = {"projectModelOverride"}.__contains__
        with (
            patch("codemie.rest_api.routers.llm_models.customer_config", new=flags),
            patch("codemie.service.llm_service.llm_service.customer_config", new=flags),
            patch("codemie.service.llm.model_access.customer_config", new=flags),
            patch("codemie.service.llm.model_availability_service.customer_config", new=flags),
            patch("codemie.service.llm.model_access.cohort_list", return_value=frozenset({"model-b"})),
            patch("codemie.service.llm.model_access.cohort_defaults", return_value=()),
            patch("codemie.service.llm.model_access.has_project_access", return_value=False),
            patch("codemie.rest_api.routers.llm_models.get_session"),
            patch("codemie.rest_api.routers.llm_models.application_repository") as repo,
            patch.object(llm_service, "get_allowed_models", return_value=LiteLLMModels(chat_models=models)),
            patch.object(llm_service, "get_all_llm_model_info", return_value=models),
            patch.object(llm_service, "get_admin_global_default_choice", return_value=None),
        ):
            repo.get_by_name.return_value = Application(id="proj-1", name="proj-1", allowed_models=["model-a"])
            yield

    def test_the_list_is_the_cohort_list(self):
        response = client.get("/v1/llm_models", params={"project_id": "proj-1"})

        assert response.status_code == 200, response.text
        assert [m["base_name"] for m in response.json()] == ["model-b"]

    def test_the_default_model_is_a_cohort_model(self):
        response = client.get("/v1/default_models/global", params={"project_id": "proj-1"})

        assert response.status_code == 200, response.text
        assert response.json()["base_name"] == "model-b"

    def test_the_projects_default_is_not_marked(self):
        from codemie.core.models import Application
        from codemie.service.llm_service.llm_service import LLMService

        project = Application(id="proj-1", name="proj-1", default_model="model-b")
        with (
            patch("codemie.rest_api.routers.llm_models.application_repository.get_by_name", return_value=project),
            patch("codemie.service.llm.model_access.cohort_list", return_value=frozenset({"model-a", "model-b"})),
            patch.object(LLMService, "default_llm_model", new_callable=PropertyMock, return_value="model-a"),
        ):
            response = client.get("/v1/llm_models", params={"project_id": "proj-1"})

        assert response.status_code == 200, response.text
        assert [m["base_name"] for m in response.json() if m["default"]] == ["model-a"]


class TestProjectAccessCheck:
    """With userModelOverride on, project_id must reference a project the user can access; otherwise 403."""

    @pytest.fixture(autouse=True)
    def plain_user(self, user):
        user.is_admin = False
        user.is_maintainer = False

    @pytest.fixture(autouse=True)
    def user_override_feature(self):
        with patch(
            "codemie.rest_api.routers.llm_models.customer_config",
            is_feature_enabled=MagicMock(return_value=True),
        ) as config:
            yield config

    @pytest.fixture
    def project_lookup(self):
        from codemie.core.models import Application

        with (
            patch("codemie.rest_api.routers.llm_models.get_session"),
            patch("codemie.rest_api.routers.llm_models.application_repository") as repo,
        ):
            repo.get_by_name.return_value = Application(id="proj-1", name="proj-1")
            yield repo

    def test_member_gets_models(self, mock_llm_service, project_lookup, user):
        user.project_names = ["proj-1"]
        mock_llm_service.get_allowed_chat_models.return_value = []

        response = client.get("/v1/llm_models", params={"project_id": "proj-1"})

        assert response.status_code == 200

    def test_non_member_gets_forbidden(self, mock_llm_service, project_lookup, user):
        user.project_names = ["other"]

        response = client.get("/v1/llm_models", params={"project_id": "proj-1"})

        assert response.status_code == 403
        mock_llm_service.get_allowed_chat_models.assert_not_called()

    def test_project_admin_gets_models(self, mock_llm_service, project_lookup, user):
        user.project_names = []
        user.admin_project_names = ["proj-1"]
        mock_llm_service.get_allowed_chat_models.return_value = []

        response = client.get("/v1/llm_models", params={"project_id": "proj-1"})

        assert response.status_code == 200

    def test_non_member_gets_forbidden_for_default_model(self, mock_llm_service, project_lookup, user):
        user.project_names = ["other"]

        response = client.get("/v1/default_models/global", params={"project_id": "proj-1"})

        assert response.status_code == 403

    def test_non_member_gets_models_with_the_feature_off(
        self, mock_llm_service, project_lookup, user, user_override_feature
    ):
        """With userModelOverride off the endpoints behave as before the feature: no access check."""
        user_override_feature.is_feature_enabled.return_value = False
        user.project_names = ["other"]
        mock_llm_service.get_allowed_chat_models.return_value = []

        response = client.get("/v1/llm_models", params={"project_id": "proj-1"})

        assert response.status_code == 200

    def test_missing_project_is_404_with_the_feature_off(
        self, mock_llm_service, project_lookup, user, user_override_feature
    ):
        user_override_feature.is_feature_enabled.return_value = False
        user.project_names = ["other"]
        project_lookup.get_by_name.return_value = None

        response = client.get("/v1/llm_models", params={"project_id": "proj-1"})

        assert response.status_code == 404

    def test_without_project_id_no_check(self, mock_llm_service, user):
        user.project_names = []
        mock_llm_service.get_allowed_chat_models.return_value = []

        response = client.get("/v1/llm_models")

        assert response.status_code == 200
