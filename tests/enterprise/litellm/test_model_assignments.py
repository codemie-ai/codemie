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

"""Tests for the per-user LiteLLM model and assignment caches (codemie.enterprise.litellm.model_assignments)."""

import time
from unittest.mock import MagicMock, patch

import pytest
from cachetools import TTLCache

from codemie.enterprise.litellm import model_assignments
from codemie.enterprise.litellm.model_assignments import (
    clear_user_model_caches,
    get_cached_litellm_models,
    get_user_model_assignments,
    is_model_assigned,
)

SERVICE_PATH = "codemie.enterprise.litellm.dependencies.get_litellm_service_or_none"


@pytest.fixture(autouse=True)
def _clear_caches():
    clear_user_model_caches()
    yield
    clear_user_model_caches()


class TestGetUserModelAssignments:
    def test_returns_models_from_key_info(self):
        service = MagicMock()
        service.get_key_spending_info.return_value = {"models": ["azure/gpt-4", "bedrock/claude"], "spend": 1.0}

        with patch(SERVICE_PATH, return_value=service):
            result = get_user_model_assignments("user-1", "sk-key")

        assert result == frozenset({"azure/gpt-4", "bedrock/claude"})

    def test_empty_models_list_means_unrestricted(self):
        service = MagicMock()
        service.get_key_spending_info.return_value = {"models": [], "spend": 0.0}

        with patch(SERVICE_PATH, return_value=service):
            assert get_user_model_assignments("user-1", "sk-key") == frozenset()

    def test_missing_models_field_fails_closed_and_is_not_cached(self):
        service = MagicMock()
        service.get_key_spending_info.return_value = {"spend": 0.0}

        with patch(SERVICE_PATH, return_value=service):
            assert get_user_model_assignments("user-1", "sk-key") is None
            assert get_user_model_assignments("user-1", "sk-key") is None

        assert service.get_key_spending_info.call_count == 2

    def test_all_proxy_models_means_unrestricted(self):
        service = MagicMock()
        service.get_key_spending_info.return_value = {"models": ["all-proxy-models", "azure/gpt-4"]}

        with patch(SERVICE_PATH, return_value=service):
            assert get_user_model_assignments("user-1", "sk-key") == frozenset()

    def test_all_team_models_means_unrestricted(self):
        service = MagicMock()
        service.get_key_spending_info.return_value = {"models": ["all-team-models"]}

        with patch(SERVICE_PATH, return_value=service):
            assert get_user_model_assignments("user-1", "sk-key") == frozenset()

    def test_null_models_field_means_unrestricted(self):
        service = MagicMock()
        service.get_key_spending_info.return_value = {"models": None, "spend": 0.0}

        with patch(SERVICE_PATH, return_value=service):
            assert get_user_model_assignments("user-1", "sk-key") == frozenset()

    @pytest.mark.parametrize(
        "key_info",
        [
            ["not", "a", "dict"],
            "models",
            {"models": "azure/gpt-4"},
            {"models": [["nested"]]},
            {"models": [None]},
        ],
    )
    def test_unexpected_key_info_shape_returns_none_and_is_not_cached(self, key_info):
        service = MagicMock()
        service.get_key_spending_info.return_value = key_info

        with patch(SERVICE_PATH, return_value=service):
            assert get_user_model_assignments("user-1", "sk-key") is None
            assert get_user_model_assignments("user-1", "sk-key") is None

        assert service.get_key_spending_info.call_count == 2

    def test_service_unavailable_returns_none_and_is_not_cached(self):
        with patch(SERVICE_PATH, return_value=None):
            assert get_user_model_assignments("user-1", "sk-key") is None

        service = MagicMock()
        service.get_key_spending_info.return_value = {"models": ["azure/gpt-4"]}
        with patch(SERVICE_PATH, return_value=service):
            assert get_user_model_assignments("user-1", "sk-key") == frozenset({"azure/gpt-4"})

    def test_empty_key_info_returns_none_and_is_not_cached(self):
        service = MagicMock()
        service.get_key_spending_info.return_value = {}

        with patch(SERVICE_PATH, return_value=service):
            assert get_user_model_assignments("user-1", "sk-key") is None
            assert get_user_model_assignments("user-1", "sk-key") is None

        assert service.get_key_spending_info.call_count == 2

    def test_api_error_returns_none_and_is_not_cached(self):
        service = MagicMock()
        service.get_key_spending_info.side_effect = RuntimeError("API error")

        with patch(SERVICE_PATH, return_value=service):
            assert get_user_model_assignments("user-1", "sk-key") is None
            assert get_user_model_assignments("user-1", "sk-key") is None

        assert service.get_key_spending_info.call_count == 2

    def test_successful_result_is_cached(self):
        service = MagicMock()
        service.get_key_spending_info.return_value = {"models": ["azure/gpt-4"]}

        with patch(SERVICE_PATH, return_value=service):
            first = get_user_model_assignments("user-1", "sk-key")
            second = get_user_model_assignments("user-1", "sk-key")

        assert first == second
        service.get_key_spending_info.assert_called_once()

    def test_entry_expires_after_ttl(self):
        short_cache = TTLCache(maxsize=10, ttl=0.01)
        service = MagicMock()
        service.get_key_spending_info.return_value = {"models": ["azure/gpt-4"]}

        with (
            patch.object(model_assignments, "_assignments_cache", short_cache),
            patch(SERVICE_PATH, return_value=service),
        ):
            get_user_model_assignments("user-1", "sk-key")
            time.sleep(0.05)
            get_user_model_assignments("user-1", "sk-key")

        assert service.get_key_spending_info.call_count == 2

    def test_cache_key_does_not_contain_raw_api_key(self):
        service = MagicMock()
        service.get_key_spending_info.return_value = {"models": ["azure/gpt-4"]}

        with patch(SERVICE_PATH, return_value=service):
            get_user_model_assignments("user-1", "sk-secret-key")

        assert len(model_assignments._assignments_cache) == 1
        assert all("sk-secret-key" not in str(key) for key in model_assignments._assignments_cache)

    def test_different_api_keys_for_same_user_are_cached_separately(self):
        service = MagicMock()
        service.get_key_spending_info.side_effect = [{"models": ["a"]}, {"models": ["b"]}]

        with patch(SERVICE_PATH, return_value=service):
            assert get_user_model_assignments("user-1", "sk-one") == frozenset({"a"})
            assert get_user_model_assignments("user-1", "sk-two") == frozenset({"b"})


class TestGetCachedLiteLLMModels:
    def test_second_call_hits_cache(self):
        service = MagicMock()
        service.get_available_models.return_value = [{"model_name": "azure/gpt-4"}]

        with patch(SERVICE_PATH, return_value=service):
            first = get_cached_litellm_models("user-1", "sk-key")
            second = get_cached_litellm_models("user-1", "sk-key")

        assert first == second == [{"model_name": "azure/gpt-4"}]
        service.get_available_models.assert_called_once()

    def test_returned_list_is_a_copy(self):
        service = MagicMock()
        service.get_available_models.return_value = [{"model_name": "azure/gpt-4"}]

        with patch(SERVICE_PATH, return_value=service):
            first = get_cached_litellm_models("user-1", "sk-key")
            first.clear()
            assert get_cached_litellm_models("user-1", "sk-key") == [{"model_name": "azure/gpt-4"}]

    def test_failure_returns_none_and_is_not_cached(self):
        failing = MagicMock()
        failing.get_available_models.side_effect = RuntimeError("down")

        with patch(SERVICE_PATH, return_value=failing):
            assert get_cached_litellm_models("user-1", "sk-key") is None

        recovered = MagicMock()
        recovered.get_available_models.return_value = [{"model_name": "azure/gpt-4"}]
        with patch(SERVICE_PATH, return_value=recovered):
            assert get_cached_litellm_models("user-1", "sk-key") == [{"model_name": "azure/gpt-4"}]

    def test_service_unavailable_returns_none(self):
        with patch(SERVICE_PATH, return_value=None):
            assert get_cached_litellm_models("user-1", "sk-key") is None

    def test_empty_result_is_returned_but_not_cached(self):
        service = MagicMock()
        service.get_available_models.return_value = []

        with patch(SERVICE_PATH, return_value=service):
            assert get_cached_litellm_models("user-1", "sk-key") == []
            assert get_cached_litellm_models("user-1", "sk-key") == []

        assert service.get_available_models.call_count == 2

    def test_entry_expires_after_ttl(self):
        short_cache = TTLCache(maxsize=10, ttl=0.01)
        service = MagicMock()
        service.get_available_models.return_value = [{"model_name": "azure/gpt-4"}]

        with patch.object(model_assignments, "_models_cache", short_cache), patch(SERVICE_PATH, return_value=service):
            get_cached_litellm_models("user-1", "sk-key")
            time.sleep(0.05)
            get_cached_litellm_models("user-1", "sk-key")

        assert service.get_available_models.call_count == 2


class TestClearUserModelCaches:
    @staticmethod
    def _populate():
        service = MagicMock()
        service.get_available_models.return_value = [{"model_name": "azure/gpt-4"}]
        service.get_key_spending_info.return_value = {"models": ["azure/gpt-4"]}
        with patch(SERVICE_PATH, return_value=service):
            for user_id in ("user-1", "user-2"):
                get_cached_litellm_models(user_id, f"sk-{user_id}")
                get_user_model_assignments(user_id, f"sk-{user_id}")

    def test_clear_for_user_drops_models_and_assignments_of_that_user_only(self):
        self._populate()

        clear_user_model_caches("user-1")

        assert [key[0] for key in model_assignments._models_cache] == ["user-2"]
        assert [key[0] for key in model_assignments._assignments_cache] == ["user-2"]

    def test_clear_all_drops_everything(self):
        self._populate()

        clear_user_model_caches()

        assert len(model_assignments._models_cache) == 0
        assert len(model_assignments._assignments_cache) == 0


class TestIsModelAssigned:
    def test_empty_assignments_allow_everything(self):
        assert is_model_assigned("azure/gpt-4", frozenset())

    def test_exact_match(self):
        assert is_model_assigned("azure/gpt-4", frozenset({"azure/gpt-4"}))
        assert not is_model_assigned("azure/gpt-3", frozenset({"azure/gpt-4"}))

    def test_wildcard_match(self):
        assert is_model_assigned("azure/gpt-4", frozenset({"azure/*"}))
        assert not is_model_assigned("bedrock/claude", frozenset({"azure/*"}))

    def test_missing_model_name_is_not_assigned_when_restricted(self):
        assert not is_model_assigned(None, frozenset({"azure/gpt-4"}))
