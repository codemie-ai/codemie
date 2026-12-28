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

"""Tests for proxy_router.py integration layer."""

from __future__ import annotations

import asyncio
import gzip
import importlib
import json
import traceback
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest
from fastapi import HTTPException
from starlette.datastructures import Headers

from codemie.core.constants import (
    BRANCH,
    CODEMIE_CLI,
    CHROME_EXTENSION,
    LLM_MODEL,
    PROJECT,
    REPOSITORY,
    HEADER_CODEMIE_CLI,
    HEADER_CODEMIE_CHROME_EXTENSION,
    HEADER_CODEMIE_CLI_BRANCH,
    HEADER_CODEMIE_CLI_MODEL,
    HEADER_CODEMIE_CLI_REPOSITORY,
    HEADER_CODEMIE_CLIENT,
    HEADER_CODEMIE_CLI_PROJECT,
    HEADER_CODEMIE_INTEGRATION,
    HEADER_CODEMIE_REQUEST_ID,
    HEADER_CODEMIE_SESSION_ID,
)
from codemie.enterprise.litellm.budget_categories import BudgetCategory
from codemie.enterprise.litellm.credentials import ResolvedLiteLLMUserCredentials
from codemie.enterprise.litellm.runtime_budget_selection import RuntimeBudgetMode
from codemie.enterprise.litellm.proxy_router import (
    LITELLM_CALL_ID_HEADER,
    LITELLM_CUSTOMER_ID_HEADER,
    SPEND_SCOPE,
    UPSTREAM_REDIRECT_REFUSED,
    BudgetAvailability,
    ProxyCaller,
    _apply_proxy_counterfactual_costs,
    _augment_models_list_response,
    _build_premium_budget_error_body,
    _check_cli_version,
    _create_global_budget_body_stream,
    _create_project_runtime_body_stream,
    _extract_model,
    _extract_request_info,
    _finalize_stream_usage_tracking,
    _handle_error_response,
    _is_models_list_endpoint,
    _prepare_proxy_headers,
    _proxy_to_llm_proxy,
    _resolve_non_premium_tracking_identity,
    _resolve_tracking_identity,
    _read_request_body,
    _resolve_budget_attribution_stream,
    _resolve_project_budget_runtime,
    _validate_project_header,
    is_budget_exceeded,
    register_proxy_endpoints,
)
from codemie.rest_api.models.settings import LiteLLMCredentials
from codemie.service.budget.budget_enums import BudgetCategory as CoreBudgetCategory
from codemie.service.cohort.cohort_access_reader import CohortLimit
from tests.enterprise.litellm.test_model_check_billing import _Funding, _no_async_session


class TestReadRequestBody:
    """Tests for _read_request_body."""

    @pytest.mark.asyncio
    async def test_valid_json_body(self):
        mock_request = MagicMock()
        mock_request.body = AsyncMock(return_value=b'{"model": "gpt-4", "messages": []}')

        body_bytes, body_json = await _read_request_body(mock_request)

        assert body_bytes == b'{"model": "gpt-4", "messages": []}'
        assert body_json == {"model": "gpt-4", "messages": []}

    @pytest.mark.asyncio
    async def test_invalid_json_returns_empty_dict(self):
        mock_request = MagicMock()
        mock_request.body = AsyncMock(return_value=b"not-json")

        body_bytes, body_json = await _read_request_body(mock_request)

        assert body_bytes == b"not-json"
        assert body_json == {}

    @pytest.mark.asyncio
    async def test_empty_body_returns_empty_dict(self):
        mock_request = MagicMock()
        mock_request.body = AsyncMock(return_value=b"")

        body_bytes, body_json = await _read_request_body(mock_request)

        assert body_bytes == b""
        assert body_json == {}

    @pytest.mark.asyncio
    async def test_get_request_no_body(self):
        """GET requests (e.g. /v1/models) have no body — returns empty dict."""
        mock_request = MagicMock()
        mock_request.body = AsyncMock(return_value=b"")

        body_bytes, body_json = await _read_request_body(mock_request)

        assert body_json == {}


class TestExtractModel:
    """Tests for _extract_model."""

    def test_model_from_body(self):
        body_json = {"model": "gpt-4o", "messages": []}
        request_info = {LLM_MODEL: "unknown"}

        assert _extract_model(body_json, request_info) == "gpt-4o"

    def test_model_from_path_params_when_body_empty(self):
        """Gemini-style: model is in URL path, not body."""
        body_json = {}
        request_info = {LLM_MODEL: "unknown"}
        path_params = {"model_name": "gemini-3-flash"}

        assert _extract_model(body_json, request_info, path_params) == "gemini-3-flash"

    def test_model_from_header_when_body_and_path_empty(self):
        body_json = {}
        request_info = {LLM_MODEL: "claude-sonnet-4-6"}

        assert _extract_model(body_json, request_info) == "claude-sonnet-4-6"

    def test_returns_none_when_all_sources_unresolvable(self):
        """GET /v1/models or /health — no model anywhere."""
        body_json = {}
        request_info = {LLM_MODEL: "unknown"}

        assert _extract_model(body_json, request_info) is None

    def test_returns_none_when_request_info_empty(self):
        assert _extract_model({}, {}) is None

    def test_body_takes_priority_over_path_params(self):
        body_json = {"model": "gpt-4o"}
        request_info = {LLM_MODEL: "unknown"}
        path_params = {"model_name": "gemini-3-flash"}

        assert _extract_model(body_json, request_info, path_params) == "gpt-4o"

    def test_path_params_take_priority_over_header(self):
        body_json = {}
        request_info = {LLM_MODEL: "claude-sonnet-4-6"}
        path_params = {"model_name": "gemini-3-flash"}

        assert _extract_model(body_json, request_info, path_params) == "gemini-3-flash"

    def test_unknown_header_treated_as_unresolvable(self):
        """Header value 'unknown' is the sentinel — must not be returned as a model name."""
        body_json = {}
        request_info = {LLM_MODEL: "unknown"}

        assert _extract_model(body_json, request_info) is None

    def test_empty_path_params_dict_falls_through_to_header(self):
        body_json = {}
        request_info = {LLM_MODEL: "claude-haiku-4-5"}
        path_params = {}

        assert _extract_model(body_json, request_info, path_params) == "claude-haiku-4-5"

    def test_none_path_params_falls_through_to_header(self):
        body_json = {}
        request_info = {LLM_MODEL: "claude-haiku-4-5"}

        assert _extract_model(body_json, request_info, path_params=None) == "claude-haiku-4-5"


class TestValidateProjectHeader:
    """Test _validate_project_header function.

    Regression for CR-009: the username fallback used to be accepted on presence
    alone (`user and user.username`), without verifying it names a real project.
    """

    def test_project_header_present_passes(self):
        headers = Headers({HEADER_CODEMIE_CLI_PROJECT: "my-project"})
        user = MagicMock()
        user.username = "someone"

        _validate_project_header(headers, user)  # should not raise

    def test_integration_header_does_not_exempt_project_check(self):
        from codemie.core.project_validator import ProjectRequiredException

        headers = Headers({HEADER_CODEMIE_INTEGRATION: "integration-1"})
        user = MagicMock()
        user.username = "not-a-real-project"
        user.default_project = None

        with patch("codemie.core.models.Application.find_by_id", return_value=None):
            with pytest.raises(ProjectRequiredException):
                _validate_project_header(headers, user)

    def test_username_fallback_accepted_when_it_resolves_to_a_real_project(self):
        headers = Headers({})
        user = MagicMock()
        user.username = "user@example.com"
        user.default_project = None

        with patch("codemie.core.models.Application.find_by_id", return_value=MagicMock()) as mock_find:
            _validate_project_header(headers, user)  # should not raise

        mock_find.assert_called_once_with("user@example.com")

    def test_username_fallback_rejected_when_it_does_not_resolve(self):
        from codemie.core.project_validator import ProjectRequiredException

        headers = Headers({})
        user = MagicMock()
        user.username = "not-a-real-project"
        user.default_project = None

        with patch("codemie.core.models.Application.find_by_id", return_value=None):
            with pytest.raises(ProjectRequiredException):
                _validate_project_header(headers, user)

    def test_default_project_fallback_accepted_without_header(self):
        headers = Headers({})
        user = MagicMock()
        user.username = "not-a-real-project"
        user.default_project = "team-project"

        with patch("codemie.core.models.Application.find_by_id", return_value=None) as mock_find:
            _validate_project_header(headers, user)  # should not raise

        mock_find.assert_not_called()

    def test_no_header_and_no_user_raises(self):
        from codemie.core.project_validator import ProjectRequiredException

        headers = Headers({})

        with pytest.raises(ProjectRequiredException):
            _validate_project_header(headers, user=None)


class TestBudgetBodyStreamWhitespaceUsername:
    """A whitespace-only username/project-runtime-user must not set litellm_customer_id,
    and the request body is passed through unchanged."""

    @pytest.mark.asyncio
    async def test_project_runtime_whitespace_username_not_set_as_customer_id(self):
        from codemie.enterprise.litellm.runtime_budget_selection import RuntimeBudgetMode

        user = MagicMock()
        user.id = "user-123"
        user.username = "someone"
        request_info = {}
        project_runtime = MagicMock()
        project_runtime.headers = {"x-litellm-customer-id": "   "}

        with (
            patch(
                "codemie.enterprise.litellm.proxy_router.select_runtime_budget_mode",
                return_value=MagicMock(mode=RuntimeBudgetMode.PROJECT_BUDGET_WITH_MEMBER_TRACKING),
            ),
        ):
            stream = await _create_project_runtime_body_stream(
                body_bytes=b"{}",
                user=user,
                request_info=request_info,
                category=BudgetCategory.PLATFORM,
                llm_model="gpt-4",
                project_name="my-project",
                project_runtime=project_runtime,
            )

        assert "litellm_customer_id" not in request_info
        assert b"".join([chunk async for chunk in stream]) == b"{}"

    @pytest.mark.asyncio
    async def test_global_budget_whitespace_username_not_set_as_customer_id(self):
        user = MagicMock()
        user.id = "user-123"
        user.username = "someone"
        request_info = {}

        with (
            patch(
                "codemie.enterprise.litellm.proxy_router.budget_service.track_proxy_budget_assignment_for_request",
                new_callable=AsyncMock,
            ),
            patch("codemie.enterprise.litellm.proxy_router.check_user_budget"),
        ):
            stream = await _create_global_budget_body_stream(
                body_bytes=b"{}",
                user=user,
                request_info=request_info,
                category=BudgetCategory.PLATFORM,
                username="   ",
                tracking_budget_id="budget-1",
                llm_model="gpt-4",
                project_name=None,
            )

        assert "litellm_customer_id" not in request_info
        assert b"".join([chunk async for chunk in stream]) == b"{}"

    @pytest.mark.asyncio
    async def test_global_budget_valid_username_sets_customer_id(self):
        user = MagicMock()
        user.id = "user-123"
        user.username = "someone"
        request_info = {}

        with (
            patch(
                "codemie.enterprise.litellm.proxy_router.budget_service.track_proxy_budget_assignment_for_request",
                new_callable=AsyncMock,
            ),
            patch("codemie.enterprise.litellm.proxy_router.check_user_budget"),
        ):
            stream = await _create_global_budget_body_stream(
                body_bytes=b"{}",
                user=user,
                request_info=request_info,
                category=BudgetCategory.PLATFORM,
                username="real-user@example.com",
                tracking_budget_id="budget-1",
                llm_model="gpt-4",
                project_name=None,
            )

        assert request_info["litellm_customer_id"] == "real-user@example.com"
        assert b"".join([chunk async for chunk in stream]) == b"{}"

    @pytest.mark.asyncio
    async def test_global_budget_stream_runs_check_user_budget_in_thread(self):
        user = MagicMock()
        user.id = "user-123"
        user.username = "someone"
        request_info = {}

        with (
            patch(
                "codemie.enterprise.litellm.proxy_router.budget_service.track_proxy_budget_assignment_for_request",
                new_callable=AsyncMock,
            ),
            patch("codemie.enterprise.litellm.proxy_router.check_user_budget") as mock_check_user_budget,
            patch(
                "codemie.enterprise.litellm.proxy_router.asyncio.to_thread",
                wraps=asyncio.to_thread,
            ) as mock_to_thread,
        ):
            await _create_global_budget_body_stream(
                body_bytes=b"{}",
                user=user,
                request_info=request_info,
                category=BudgetCategory.PLATFORM,
                username="real-user@example.com",
                tracking_budget_id="budget-1",
                llm_model="gpt-4",
                project_name=None,
            )

        mock_to_thread.assert_awaited_once()
        assert mock_to_thread.await_args.args[0] is mock_check_user_budget
        mock_check_user_budget.assert_called_once_with(
            username="real-user@example.com",
            budget_id="budget-1",
            user_id="user-123",
        )


class TestExtractRequestInfo:
    """Test _extract_request_info function."""

    def test_extract_all_headers(self):
        """Test extracting all request info when headers present."""
        headers = Headers(
            {
                HEADER_CODEMIE_CLIENT: "cli",
                HEADER_CODEMIE_SESSION_ID: "session-123",
                HEADER_CODEMIE_REQUEST_ID: "request-456",
                HEADER_CODEMIE_CLI_MODEL: "gpt-4",
                "User-Agent": "CodeMie CLI/1.0",
            }
        )

        result = _extract_request_info(headers)

        assert result["client_type"] == "cli"
        assert result["session_id"] == "session-123"
        assert result["request_id"] == "request-456"
        assert result["llm_model"] == "gpt-4"
        assert result["user_agent"] == "CodeMie CLI/1.0"

    def test_extract_with_missing_headers(self):
        """Test extracting request info with missing headers (defaults)."""
        headers = Headers({})

        result = _extract_request_info(headers)

        assert result["client_type"] == "unknown"
        # session_id and request_id should be UUIDs (not empty)
        assert len(result["session_id"]) > 0
        assert len(result["request_id"]) > 0
        assert result["llm_model"] == "unknown"
        assert result["user_agent"] == "unknown"

    def test_extract_with_httpx_headers(self):
        """Test extracting from httpx.Headers."""
        headers = httpx.Headers(
            {
                HEADER_CODEMIE_CLIENT: "web",
                HEADER_CODEMIE_CLI_MODEL: "claude-3",
            }
        )

        result = _extract_request_info(headers)

        assert result["client_type"] == "web"
        assert result["llm_model"] == "claude-3"

    def test_extract_with_dict(self):
        """Test extracting from plain dict."""
        headers = {
            HEADER_CODEMIE_CLIENT: "api",
        }

        result = _extract_request_info(headers)

        assert result["client_type"] == "api"

    def test_extract_cli_header_present(self):
        """Test that X-CodeMie-CLI header is extracted into CODEMIE_CLI key."""
        headers = Headers(
            {
                HEADER_CODEMIE_CLI: "codemie-claude/1.2.0",
            }
        )

        result = _extract_request_info(headers)

        assert result[CODEMIE_CLI] == "codemie-claude/1.2.0"

    def test_extract_cli_header_absent(self):
        """Test that missing X-CodeMie-CLI header produces empty string (non-CLI)."""
        headers = Headers({})

        result = _extract_request_info(headers)

        assert result[CODEMIE_CLI] == ""

    def test_extract_chrome_extension_header_present(self):
        """X-CodeMie-Chrome-Extension header is extracted into the CHROME_EXTENSION key."""
        headers = Headers({HEADER_CODEMIE_CHROME_EXTENSION: "0.3.2"})

        result = _extract_request_info(headers)

        assert result[CHROME_EXTENSION] == "0.3.2"

    def test_extract_chrome_extension_header_absent(self):
        """Missing X-CodeMie-Chrome-Extension header produces empty string (not extension)."""
        headers = Headers({})

        result = _extract_request_info(headers)

        assert result[CHROME_EXTENSION] == ""

    def test_project_taken_from_header_when_present(self):
        """Project header takes precedence over user fallback."""
        headers = Headers({HEADER_CODEMIE_CLI_PROJECT: "my-project"})
        user = MagicMock()
        user.username = "user@example.com"
        user.project_names = ["my-project"]  # a header is honoured for members only (EPMCDME-16625)
        user.admin_project_names = []
        user.default_project = None

        result = _extract_request_info(headers, user)

        assert result[PROJECT] == "my-project"

    def test_project_falls_back_to_user_username_when_header_missing(self):
        """Missing project header falls back to user.username for legacy CLI clients."""
        headers = Headers({})
        user = MagicMock()
        user.username = "user@example.com"
        user.default_project = None

        result = _extract_request_info(headers, user)

        assert result[PROJECT] == "user@example.com"

    def test_project_falls_back_to_default_project_when_header_missing(self):
        """AC8: header missing, user has a default project -> charged to default project."""
        headers = Headers({})
        user = MagicMock()
        user.username = "user@example.com"
        user.default_project = "my-default-project"

        result = _extract_request_info(headers, user)

        assert result[PROJECT] == "my-default-project"

    def test_project_header_wins_over_default_project(self):
        """AC9: explicit header wins regardless of default, unchanged."""
        headers = Headers({HEADER_CODEMIE_CLI_PROJECT: "explicit-project"})
        user = MagicMock()
        user.username = "user@example.com"
        user.project_names = ["explicit-project"]  # a header is honoured for members only (EPMCDME-16625)
        user.admin_project_names = []
        user.default_project = "my-default-project"

        result = _extract_request_info(headers, user)

        assert result[PROJECT] == "explicit-project"

    def test_project_empty_when_header_missing_and_no_user(self):
        """Missing header and no user produces empty string."""
        headers = Headers({})

        result = _extract_request_info(headers, user=None)

        assert result[PROJECT] == ""

    def test_extract_request_info_repository_and_branch_empty_string_when_missing(self):
        """Missing Repository/Branch headers default to "" (str), matching the pre-decode behavior."""
        headers = Headers({})

        result = _extract_request_info(headers)

        assert result[REPOSITORY] == ""
        assert result[BRANCH] == ""

    def test_extract_request_info_decodes_percent_encoded_repository_and_branch(self):
        """Percent-encoded Repository/Branch headers are decoded before storage; Project is stored as sent."""
        headers = Headers(
            {
                HEADER_CODEMIE_CLI_REPOSITORY: "clients/my%20repo",
                HEADER_CODEMIE_CLI_BRANCH: "feature/%D1%82%D0%B5%D1%81%D1%82",
                HEADER_CODEMIE_CLI_PROJECT: "my%20project",
            }
        )

        result = _extract_request_info(headers)

        assert result[REPOSITORY] == "clients/my repo"
        assert result[BRANCH] == "feature/тест"
        assert result[PROJECT] == "my%20project"

    def test_extract_request_info_raw_header_passthrough(self):
        """Unencoded Repository/Branch headers round-trip unchanged (old CLIs)."""
        headers = Headers(
            {
                HEADER_CODEMIE_CLI_REPOSITORY: "org/repo",
                HEADER_CODEMIE_CLI_BRANCH: "main",
            }
        )

        result = _extract_request_info(headers)

        assert result[REPOSITORY] == "org/repo"
        assert result[BRANCH] == "main"


class TestResolveProjectBudgetRuntime:
    """Tests for _resolve_project_budget_runtime."""

    @staticmethod
    def _build_session_context(session: MagicMock) -> MagicMock:
        context = MagicMock()
        context.__aenter__ = AsyncMock(return_value=session)
        context.__aexit__ = AsyncMock(return_value=None)
        return context

    @pytest.mark.asyncio
    async def test_returns_none_without_project_name_and_skips_runtime_resolution(self):
        user = MagicMock()
        user.id = "user-1"
        user.username = "user@example.com"
        request_info = {LLM_MODEL: "gpt-4.1-mini"}

        with patch(
            "codemie.enterprise.litellm.proxy_router.ensure_project_member_runtime_ready",
            new_callable=AsyncMock,
        ) as mock_ensure:
            with patch(
                "codemie.enterprise.litellm.proxy_router.budget_resolution_service.resolve",
                new_callable=AsyncMock,
            ) as mock_resolve:
                with patch(
                    "codemie.enterprise.litellm.proxy_router.budget_resolution_service.dispatch_runtime",
                    new_callable=AsyncMock,
                ) as mock_dispatch:
                    result = await _resolve_project_budget_runtime(
                        user=user,
                        category=BudgetCategory.CLI,
                        request_info=request_info,
                    )

        assert result is None
        mock_ensure.assert_not_called()
        mock_resolve.assert_not_called()
        mock_dispatch.assert_not_called()

    @pytest.mark.asyncio
    async def test_awaits_member_sync_before_dispatch_and_applies_provider_overrides(self):
        user = MagicMock()
        user.id = "user-1"
        user.username = "user@example.com"
        request_info = {PROJECT: "project-a", LLM_MODEL: "gpt-4.1-mini"}
        session = MagicMock()
        session_context = self._build_session_context(session)
        resolved_context = MagicMock()
        provider_result = MagicMock()
        provider_result.headers = {"x-budget-header": "budget-value", "x-litellm-customer-id": "runtime-subject"}
        provider_result.api_key = "provider-api-key"
        provider_result.base_url = "https://runtime.provider"

        call_order: list[str] = []

        async def _ensure_side_effect(*, user_id: str, username: str, project_name: str, budget_category):
            assert user_id == user.id
            assert username == user.username
            assert project_name == "project-a"
            assert budget_category == CoreBudgetCategory.CLI
            call_order.append("ensure")

        async def _resolve_side_effect(*args, **kwargs):
            call_order.append("resolve")
            return resolved_context

        async def _dispatch_side_effect(*args, **kwargs):
            call_order.append("dispatch")
            return provider_result

        with patch(
            "codemie.enterprise.litellm.proxy_router.ensure_project_member_runtime_ready",
            new_callable=AsyncMock,
            side_effect=_ensure_side_effect,
        ):
            with patch(
                "codemie.enterprise.litellm.proxy_router.get_async_session",
                return_value=session_context,
            ):
                with patch(
                    "codemie.enterprise.litellm.proxy_router.budget_resolution_service.resolve",
                    new_callable=AsyncMock,
                    side_effect=_resolve_side_effect,
                ):
                    with patch(
                        "codemie.enterprise.litellm.proxy_router.budget_resolution_service.dispatch_runtime",
                        new_callable=AsyncMock,
                        side_effect=_dispatch_side_effect,
                    ):
                        result = await _resolve_project_budget_runtime(
                            user=user,
                            category=BudgetCategory.CLI,
                            request_info=request_info,
                        )

        assert result is provider_result
        assert call_order == ["ensure", "resolve", "dispatch"]
        assert request_info["budget_provider_headers"] == {
            "x-budget-header": "budget-value",
            "x-litellm-customer-id": "runtime-subject",
        }
        assert request_info["budget_provider_api_key"] == "provider-api-key"
        assert request_info["budget_provider_base_url"] == "https://runtime.provider"

    @pytest.mark.asyncio
    async def test_member_sync_failure_propagates_without_fallback(self):
        user = MagicMock()
        user.id = "user-1"
        user.username = "user@example.com"
        request_info = {PROJECT: "project-a", LLM_MODEL: "gpt-4.1-mini"}
        session_context = self._build_session_context(MagicMock())

        with patch(
            "codemie.enterprise.litellm.proxy_router.ensure_project_member_runtime_ready",
            new_callable=AsyncMock,
            side_effect=RuntimeError("sync failed"),
        ):
            with patch(
                "codemie.enterprise.litellm.proxy_router.get_async_session",
                return_value=session_context,
            ):
                with patch(
                    "codemie.enterprise.litellm.proxy_router.budget_resolution_service.resolve",
                    new_callable=AsyncMock,
                ) as mock_resolve:
                    with patch(
                        "codemie.enterprise.litellm.proxy_router.budget_resolution_service.dispatch_runtime",
                        new_callable=AsyncMock,
                    ) as mock_dispatch:
                        with pytest.raises(RuntimeError, match="sync failed"):
                            await _resolve_project_budget_runtime(
                                user=user,
                                category=BudgetCategory.CLI,
                                request_info=request_info,
                            )

        mock_resolve.assert_not_called()
        mock_dispatch.assert_not_called()


class TestResolveNonPremiumTrackingIdentity:
    """Tests for non-premium proxy budget category selection."""

    def test_chrome_extension_request_uses_platform_even_when_cli_budget_configured(self):
        """Extension traffic (client_type=codemie-chrome-extension, no CLI marker) must
        bill to PLATFORM, never CLI — this is the core guarantee behind EPMCDME-14260."""
        user = MagicMock()
        user.username = "user@example.com"
        request_info = {
            LLM_MODEL: "gpt-4.1-mini",
            "client_type": "codemie-chrome-extension",
            CODEMIE_CLI: "",
            CHROME_EXTENSION: "0.3.2",
        }
        category_budget_ids = {
            BudgetCategory.PLATFORM.value: "platform-budget",
            BudgetCategory.CLI.value: "cli-budget",
        }

        with patch(
            "codemie.enterprise.litellm.proxy_router.get_category_budget_id",
            return_value="cli-budget",
        ):
            category, username, budget_id, llm_model = _resolve_non_premium_tracking_identity(
                user=user,
                request_info=request_info,
                category_budget_ids=category_budget_ids,
                llm_model="gpt-4.1-mini",
            )

        assert category == BudgetCategory.PLATFORM
        assert username == "user@example.com"
        assert budget_id == "platform-budget"
        assert llm_model == "gpt-4.1-mini"

    def test_web_request_uses_platform_even_when_cli_budget_configured(self):
        user = MagicMock()
        user.username = "user@example.com"
        request_info = {
            LLM_MODEL: "gpt-4.1-mini",
            "client_type": "web",
            CODEMIE_CLI: "",
        }
        category_budget_ids = {
            BudgetCategory.PLATFORM.value: "platform-budget",
            BudgetCategory.CLI.value: "cli-budget",
        }

        with patch(
            "codemie.enterprise.litellm.proxy_router.get_category_budget_id",
            return_value="cli-budget",
        ):
            category, username, budget_id, llm_model = _resolve_non_premium_tracking_identity(
                user=user,
                request_info=request_info,
                category_budget_ids=category_budget_ids,
                llm_model="gpt-4.1-mini",
            )

        assert category == BudgetCategory.PLATFORM
        assert username == "user@example.com"
        assert budget_id == "platform-budget"
        assert llm_model == "gpt-4.1-mini"

    def test_cli_header_request_uses_cli_budget(self):
        user = MagicMock()
        user.username = "user@example.com"
        request_info = {
            LLM_MODEL: "gpt-4.1-mini",
            "client_type": "web",
            CODEMIE_CLI: "codemie-cli/1.2.3",
        }
        category_budget_ids = {
            BudgetCategory.PLATFORM.value: "platform-budget",
            BudgetCategory.CLI.value: "cli-budget",
        }

        category, username, budget_id, llm_model = _resolve_non_premium_tracking_identity(
            user=user,
            request_info=request_info,
            category_budget_ids=category_budget_ids,
            llm_model="gpt-4.1-mini",
        )

        assert category == BudgetCategory.CLI
        assert username == "user@example.com_codemie_cli"
        assert budget_id == "cli-budget"
        assert llm_model == "gpt-4.1-mini"


class TestResolveTrackingIdentity:
    """Tests for availability-first proxy budget category selection."""

    def test_project_platform_only_suppresses_global_premium_selection(self):
        from codemie.enterprise.litellm.proxy_router import BudgetAvailability

        user = MagicMock()
        user.id = "user-1"
        user.username = "user@example.com"
        request_info = {
            PROJECT: "proj-a",
            LLM_MODEL: "claude-opus-4-6-20260205",
            CODEMIE_CLI: "",
            "client_type": "web",
        }
        availability = BudgetAvailability(
            user_budget_ids={
                BudgetCategory.PLATFORM.value: None,
                BudgetCategory.CLI.value: None,
                BudgetCategory.PREMIUM_MODELS.value: None,
            },
            project_scopes={BudgetCategory.PLATFORM},
        )

        with patch(
            "codemie.enterprise.litellm.proxy_router.get_premium_username",
            return_value="user@example.com_codemie_premium_models",
        ):
            category, username, tracking_budget_id, llm_model = _resolve_tracking_identity(
                user=user,
                request_info=request_info,
                availability=availability,
            )

        assert category == BudgetCategory.PLATFORM
        assert username == "user@example.com"
        assert tracking_budget_id is None
        assert llm_model == "claude-opus-4-6-20260205"

    def test_project_platform_only_suppresses_global_cli_selection(self):
        from codemie.enterprise.litellm.proxy_router import BudgetAvailability

        user = MagicMock()
        user.id = "user-1"
        user.username = "user@example.com"
        request_info = {
            PROJECT: "proj-a",
            LLM_MODEL: "gpt-4.1-mini",
            CODEMIE_CLI: "codemie-cli/1.2.3",
            "client_type": "web",
        }
        availability = BudgetAvailability(
            user_budget_ids={
                BudgetCategory.PLATFORM.value: None,
                BudgetCategory.CLI.value: None,
                BudgetCategory.PREMIUM_MODELS.value: None,
            },
            project_scopes={BudgetCategory.PLATFORM},
        )

        category, username, tracking_budget_id, llm_model = _resolve_tracking_identity(
            user=user,
            request_info=request_info,
            availability=availability,
        )

        assert category == BudgetCategory.PLATFORM
        assert username == "user@example.com"
        assert tracking_budget_id is None
        assert llm_model == "gpt-4.1-mini"


class TestProbeProjectBudgetScopes:
    """Tests for project budget availability probing."""

    @pytest.mark.asyncio
    async def test_probe_project_budget_scopes_populates_resolution_cache_for_all_categories(self):
        from codemie.enterprise.litellm.proxy_router import _probe_project_budget_scopes
        from codemie.service.budget.budget_resolution_service import (
            BudgetScope as CoreBudgetScope,
            ResolvedBudgetContext,
        )

        fake_session = MagicMock()
        ctx = MagicMock()
        ctx.__aenter__ = AsyncMock(return_value=fake_session)
        ctx.__aexit__ = AsyncMock(return_value=None)

        rows = {
            BudgetCategory.PLATFORM: ResolvedBudgetContext(
                scope=CoreBudgetScope.PROJECT,
                project_name="proj-a",
                budget_category=CoreBudgetCategory.PLATFORM,
                budget_id="budget-platform",
            ),
            BudgetCategory.CLI: ResolvedBudgetContext(
                scope=CoreBudgetScope.PROJECT,
                project_name="proj-a",
                budget_category=CoreBudgetCategory.CLI,
                budget_id="budget-cli",
            ),
        }

        with (
            patch("codemie.clients.postgres.get_async_session", return_value=ctx),
            patch(
                "codemie.service.budget.budget_resolution_service.project_budget_assignment_repository.get_project_budget_categories_batch",
                new=AsyncMock(return_value=rows),
            ),
        ):
            scopes = await _probe_project_budget_scopes("proj-a", "user-1")

        assert scopes == {BudgetCategory.PLATFORM, BudgetCategory.CLI}
        assert all(type(scope) is BudgetCategory for scope in scopes)

    @pytest.mark.parametrize("client_type", ["codemie-cli", "codemie_cli"])
    def test_cli_client_type_uses_cli_budget(self, client_type):
        user = MagicMock()
        user.username = "user@example.com"
        request_info = {
            LLM_MODEL: "gpt-4.1-mini",
            "client_type": client_type,
            CODEMIE_CLI: "",
        }
        category_budget_ids = {
            BudgetCategory.PLATFORM.value: "platform-budget",
            BudgetCategory.CLI.value: "cli-budget",
        }

        category, username, budget_id, llm_model = _resolve_non_premium_tracking_identity(
            user=user,
            request_info=request_info,
            category_budget_ids=category_budget_ids,
            llm_model="gpt-4.1-mini",
        )

        assert category == BudgetCategory.CLI
        assert username == "user@example.com_codemie_cli"
        assert budget_id == "cli-budget"
        assert llm_model == "gpt-4.1-mini"


class TestPrepareProxyHeaders:
    """Test _prepare_proxy_headers function."""

    def test_prepare_headers_filters_hop_by_hop(self):
        """Test that hop-by-hop headers are filtered out."""
        mock_request = MagicMock()
        mock_request.headers = Headers(
            {
                "content-type": "application/json",
                "connection": "keep-alive",
                "host": "example.com",
                "transfer-encoding": "chunked",
                HEADER_CODEMIE_CLIENT: "cli",
                HEADER_CODEMIE_CHROME_EXTENSION: "0.3.2",
                "authorization": "Bearer old-token",
            }
        )

        with patch("codemie.enterprise.litellm.proxy_router.config") as mock_config:
            mock_config.LITE_LLM_APP_KEY = "test-app-key"
            mock_config.LITE_LLM_PROXY_APP_KEY = ""
            with patch("codemie.enterprise.litellm.proxy_router.litellm_context") as mock_context:
                mock_context.get.side_effect = LookupError()

                result = _prepare_proxy_headers(mock_request)

        # Should keep content-type
        assert "content-type" in result
        assert result["content-type"] == "application/json"

        # Should filter out hop-by-hop headers
        assert "connection" not in result
        assert "host" not in result
        assert "transfer-encoding" not in result
        assert HEADER_CODEMIE_CLIENT.lower() not in result
        assert HEADER_CODEMIE_CHROME_EXTENSION.lower() not in result

        # Should fall back to app key when proxy key is not set
        assert result["Authorization"] == "Bearer test-app-key"

    def test_prepare_headers_uses_proxy_key_when_set(self):
        """Test that proxy key takes precedence over app key when configured."""
        mock_request = MagicMock()
        mock_request.headers = Headers({"content-type": "application/json"})

        with patch("codemie.enterprise.litellm.proxy_router.config") as mock_config:
            mock_config.LITE_LLM_APP_KEY = "platform-key"
            mock_config.LITE_LLM_PROXY_APP_KEY = "proxy-key"
            with patch("codemie.enterprise.litellm.proxy_router.litellm_context") as mock_context:
                mock_context.get.side_effect = LookupError()

                result = _prepare_proxy_headers(mock_request)

        assert result["Authorization"] == "Bearer proxy-key"

    def test_prepare_headers_ignores_integration_header_without_user_credentials(self):
        """Integration header should not select project credentials for proxy auth."""
        mock_request = MagicMock()
        mock_request.headers = Headers(
            {
                "content-type": "application/json",
                HEADER_CODEMIE_INTEGRATION: "project-integration",
            }
        )

        with patch("codemie.enterprise.litellm.proxy_router.config") as mock_config:
            mock_config.LITE_LLM_APP_KEY = "platform-key"
            mock_config.LITE_LLM_PROXY_APP_KEY = ""
            with patch("codemie.enterprise.litellm.proxy_router.litellm_context") as mock_context:
                mock_context.get.side_effect = LookupError()

                result = _prepare_proxy_headers(mock_request, request_info={}, user_credentials=None)

        assert result["Authorization"] == "Bearer platform-key"

    def test_prepare_headers_uses_resolved_user_credentials(self):
        """Resolved user credentials should be used for proxy auth."""
        mock_request = MagicMock()
        mock_request.headers = Headers({"content-type": "application/json"})
        user_credentials = ResolvedLiteLLMUserCredentials(
            credentials=LiteLLMCredentials(api_key="sk-user", url=""),
            setting_id="setting-1",
            alias="personal-key",
        )

        with patch("codemie.enterprise.litellm.proxy_router.litellm_context") as mock_context:
            mock_context.get.side_effect = LookupError()

            result = _prepare_proxy_headers(
                mock_request,
                request_info={},
                user_credentials=user_credentials,
            )

        assert result["Authorization"] == "Bearer sk-user"

    def test_prepare_headers_prefers_project_budget_key_over_user_credentials(self):
        """Project budget runtime key has higher precedence than user credentials."""
        mock_request = MagicMock()
        mock_request.headers = Headers({"content-type": "application/json"})
        user_credentials = ResolvedLiteLLMUserCredentials(
            credentials=LiteLLMCredentials(api_key="sk-user", url=""),
            setting_id="setting-1",
            alias="personal-key",
        )
        request_info = {"budget_provider_api_key": "project-budget-key"}

        with patch("codemie.enterprise.litellm.proxy_router.litellm_context") as mock_context:
            mock_context.get.side_effect = LookupError()

            result = _prepare_proxy_headers(
                mock_request,
                request_info=request_info,
                user_credentials=user_credentials,
            )

        assert result["Authorization"] == "Bearer project-budget-key"

    def test_prepare_headers_sets_customer_header_from_litellm_customer_id(self):
        mock_request = MagicMock()
        mock_request.headers = Headers({"content-type": "application/json"})

        with patch("codemie.enterprise.litellm.proxy_router.litellm_context") as mock_context:
            mock_context.get.side_effect = LookupError()

            result = _prepare_proxy_headers(
                mock_request,
                request_info={"litellm_customer_id": "user@example.com"},
            )

        assert result["x-litellm-customer-id"] == "user@example.com"

    def test_prepare_headers_sets_customer_header_from_budget_provider_headers(self):
        mock_request = MagicMock()
        mock_request.headers = Headers({"content-type": "application/json"})

        with patch("codemie.enterprise.litellm.proxy_router.litellm_context") as mock_context:
            mock_context.get.side_effect = LookupError()

            result = _prepare_proxy_headers(
                mock_request,
                request_info={"budget_provider_headers": {"x-litellm-customer-id": "ref"}},
            )

        assert result["x-litellm-customer-id"] == "ref"

    def test_prepare_headers_with_context(self):
        """Test preparing headers with litellm context."""
        mock_request = MagicMock()
        mock_request.headers = Headers(
            {
                "content-type": "application/json",
            }
        )

        mock_context_obj = MagicMock()

        with patch("codemie.enterprise.litellm.proxy_router.config") as mock_config:
            mock_config.LITE_LLM_APP_KEY = "test-app-key"
            mock_config.LITE_LLM_PROXY_APP_KEY = ""
            with patch("codemie.enterprise.litellm.proxy_router.litellm_context") as mock_context:
                mock_context.get.return_value = mock_context_obj
                with patch("codemie.enterprise.litellm.proxy_router.generate_litellm_headers_from_context") as mock_gen:
                    mock_gen.return_value = {"x-custom-header": "custom-value"}

                    result = _prepare_proxy_headers(mock_request)

        assert result["Authorization"] == "Bearer test-app-key"
        assert result["x-custom-header"] == "custom-value"

    def test_codemie_branch_header_with_unicode_is_stripped(self):
        """Regression test for EPMCDME-12571: non-ASCII branch name must not reach httpx."""
        mock_request = MagicMock()
        mock_request.headers = Headers(
            {
                "content-type": "application/json",
                HEADER_CODEMIE_CLI_BRANCH: "Función nueva",
            }
        )
        with patch("codemie.enterprise.litellm.proxy_router.config") as mock_config:
            mock_config.LITE_LLM_APP_KEY = "test-app-key"
            mock_config.LITE_LLM_PROXY_APP_KEY = ""
            with patch("codemie.enterprise.litellm.proxy_router.litellm_context") as mock_ctx:
                mock_ctx.get.side_effect = LookupError()
                result = _prepare_proxy_headers(mock_request)

        assert HEADER_CODEMIE_CLI_BRANCH.lower() not in result
        assert "content-type" in result

    def test_an_inbound_litellm_call_id_is_stripped(self):
        """A failure row's key is LiteLLM's call id; a client must not get to choose it."""
        mock_request = MagicMock()
        mock_request.headers = Headers({"content-type": "application/json", LITELLM_CALL_ID_HEADER: "attacker-chosen"})
        with patch("codemie.enterprise.litellm.proxy_router.config") as mock_config:
            mock_config.LITE_LLM_APP_KEY = "test-app-key"
            mock_config.LITE_LLM_PROXY_APP_KEY = ""
            with patch("codemie.enterprise.litellm.proxy_router.litellm_context") as mock_ctx:
                mock_ctx.get.side_effect = LookupError()
                result = _prepare_proxy_headers(mock_request)

        forwarded = {k.lower() for k in result}
        assert LITELLM_CALL_ID_HEADER not in forwarded
        assert "content-type" in forwarded

    def test_an_inbound_litellm_end_user_id_is_stripped(self):
        mock_request = MagicMock()
        mock_request.headers = Headers({"content-type": "application/json", "X-LiteLLM-End-User-Id": "someone-else"})
        with patch("codemie.enterprise.litellm.proxy_router.config") as mock_config:
            mock_config.LITE_LLM_APP_KEY = "test-app-key"
            mock_config.LITE_LLM_PROXY_APP_KEY = ""
            with patch("codemie.enterprise.litellm.proxy_router.litellm_context") as mock_ctx:
                mock_ctx.get.side_effect = LookupError()
                result = _prepare_proxy_headers(mock_request)

        forwarded = {k.lower() for k in result}
        assert "x-litellm-end-user-id" not in forwarded
        assert "content-type" in forwarded

    def test_all_codemie_internal_headers_are_stripped(self):
        """All nine HEADER_CODEMIE_* headers must be stripped before forwarding."""
        mock_request = MagicMock()
        mock_request.headers = Headers(
            {
                "content-type": "application/json",
                HEADER_CODEMIE_CLI: "codemie-cli/1.0.0",
                HEADER_CODEMIE_CLI_MODEL: "gpt-4o",
                HEADER_CODEMIE_CLI_BRANCH: "Función nueva",
                HEADER_CODEMIE_CLI_REPOSITORY: "https://example.com/repo",
                HEADER_CODEMIE_CLI_PROJECT: "my-project",
                HEADER_CODEMIE_INTEGRATION: "integration-id",
                HEADER_CODEMIE_CLIENT: "cli",
                HEADER_CODEMIE_SESSION_ID: "session-uuid",
                HEADER_CODEMIE_REQUEST_ID: "request-uuid",
                LITELLM_CUSTOMER_ID_HEADER: "attacker-value",
            }
        )
        with patch("codemie.enterprise.litellm.proxy_router.config") as mock_config:
            mock_config.LITE_LLM_APP_KEY = "test-app-key"
            mock_config.LITE_LLM_PROXY_APP_KEY = ""
            with patch("codemie.enterprise.litellm.proxy_router.litellm_context") as mock_ctx:
                mock_ctx.get.side_effect = LookupError()
                result = _prepare_proxy_headers(mock_request)

        for header_const in [
            HEADER_CODEMIE_CLI,
            HEADER_CODEMIE_CLI_MODEL,
            HEADER_CODEMIE_CLI_BRANCH,
            HEADER_CODEMIE_CLI_REPOSITORY,
            HEADER_CODEMIE_CLI_PROJECT,
            HEADER_CODEMIE_INTEGRATION,
            HEADER_CODEMIE_CLIENT,
            HEADER_CODEMIE_SESSION_ID,
            HEADER_CODEMIE_REQUEST_ID,
        ]:
            assert header_const.lower() not in result, f"{header_const} should be stripped"
        assert LITELLM_CUSTOMER_ID_HEADER.lower() not in result, "x-litellm-customer-id should be stripped"
        assert "content-type" in result

    def test_non_codemie_headers_pass_through(self):
        """Non-internal headers must survive _prepare_proxy_headers unchanged."""
        mock_request = MagicMock()
        mock_request.headers = Headers(
            {
                "content-type": "application/json",
                "x-custom-client-header": "some-value",
            }
        )
        with patch("codemie.enterprise.litellm.proxy_router.config") as mock_config:
            mock_config.LITE_LLM_APP_KEY = "test-app-key"
            mock_config.LITE_LLM_PROXY_APP_KEY = ""
            with patch("codemie.enterprise.litellm.proxy_router.litellm_context") as mock_ctx:
                mock_ctx.get.side_effect = LookupError()
                result = _prepare_proxy_headers(mock_request)

        assert "content-type" in result
        assert "x-custom-client-header" in result


async def _collect_stream(stream) -> bytes:
    return b"".join([chunk async for chunk in stream])


class TestResolveBudgetAttributionStream:
    """Test _resolve_budget_attribution_stream function."""

    @pytest.mark.asyncio
    async def test_premium_model_uses_premium_budget_id(self):
        """Premium model requests must pass the premium budget id to budget checks."""
        from codemie.enterprise.litellm.proxy_router import _resolve_budget_attribution_stream

        user = MagicMock()
        user.username = "user@example.com"
        request_info = {"llm_model": "claude-opus-4", "session_id": "session-123", "request_id": "request-456"}

        with patch("codemie.enterprise.litellm.proxy_router.get_premium_username") as mock_get_premium_username:
            mock_get_premium_username.return_value = "user@example.com_codemie_premium_models"
            with patch(
                "codemie.enterprise.litellm.proxy_router.get_category_budget_id",
                return_value="premium_models",
            ):
                with patch("codemie.enterprise.litellm.proxy_router.check_user_budget") as mock_check_user_budget:
                    result = await _resolve_budget_attribution_stream(
                        body_bytes=b"{}",
                        user=user,
                        request_info=request_info,
                    )

        assert await _collect_stream(result) == b"{}"
        mock_check_user_budget.assert_called_once_with(
            username="user@example.com_codemie_premium_models",
            budget_id="premium_models",
            user_id=user.id,
        )
        assert request_info["litellm_customer_id"] == "user@example.com_codemie_premium_models"

    @pytest.mark.asyncio
    async def test_premium_model_uses_runtime_assigned_budget_without_predefined_budget(self):
        """Runtime-assigned premium budget must enable premium routing without predefined config."""
        from codemie.enterprise.litellm.proxy_router import _resolve_budget_attribution_stream

        user = MagicMock()
        user.id = "user-1"
        user.username = "user@example.com"
        request_info = {
            "llm_model": "claude-opus-4-6-20260205",
            "session_id": "session-123",
            "request_id": "request-456",
        }

        with patch(
            "codemie.enterprise.litellm.proxy_router.get_premium_username",
            return_value="user@example.com_codemie_premium_models",
        ):
            with patch("codemie.enterprise.litellm.proxy_router.get_category_budget_id", return_value=None):
                with patch(
                    "codemie.enterprise.litellm.proxy_router.budget_service.get_all_category_budget_ids_for_request",
                    new=AsyncMock(
                        return_value={
                            "platform": None,
                            "cli": None,
                            "premium_models": "runtime-premium-budget",
                        }
                    ),
                ):
                    with patch("codemie.enterprise.litellm.proxy_router.check_user_budget") as mock_check_user_budget:
                        result = await _resolve_budget_attribution_stream(
                            body_bytes=b"{}",
                            user=user,
                            request_info=request_info,
                        )

        assert await _collect_stream(result) == b"{}"
        mock_check_user_budget.assert_called_once_with(
            username="user@example.com_codemie_premium_models",
            budget_id="runtime-premium-budget",
            user_id=user.id,
        )
        assert request_info["litellm_customer_id"] == "user@example.com_codemie_premium_models"

    @pytest.mark.asyncio
    async def test_regular_model_keeps_default_budget_flow(self):
        """Non-premium requests should not pass an explicit premium budget id."""
        from codemie.enterprise.litellm.proxy_router import _resolve_budget_attribution_stream

        user = MagicMock()
        user.username = "user@example.com"
        request_info = {"llm_model": "gpt-4.1-mini", "session_id": "session-123", "request_id": "request-456"}

        with patch("codemie.enterprise.litellm.proxy_router.get_premium_username", return_value=None):
            with patch("codemie.enterprise.litellm.proxy_router.check_user_budget") as mock_check_user_budget:
                result = await _resolve_budget_attribution_stream(
                    body_bytes=b"{}",
                    user=user,
                    request_info=request_info,
                )

        assert await _collect_stream(result) == b"{}"
        mock_check_user_budget.assert_called_once_with(
            username="user@example.com", budget_id="default", user_id=user.id
        )
        assert request_info["litellm_customer_id"] == "user@example.com"

    @pytest.mark.asyncio
    async def test_non_premium_web_request_uses_platform_budget_even_when_cli_configured(self):
        """Non-premium web proxy requests should not use the dedicated CLI budget."""
        from codemie.enterprise.litellm.proxy_router import _resolve_budget_attribution_stream

        user = MagicMock()
        user.id = "user-1"
        user.username = "user@example.com"
        request_info = {
            "llm_model": "gpt-4.1-mini",
            "session_id": "session-123",
            "request_id": "request-456",
            "client_type": "web",
            CODEMIE_CLI: "",
        }

        with patch("codemie.enterprise.litellm.proxy_router.get_premium_username", return_value=None):
            with patch(
                "codemie.enterprise.litellm.proxy_router.budget_service.get_all_category_budget_ids_for_request",
                new=AsyncMock(
                    return_value={
                        "platform": "platform-budget",
                        "cli": "cli-budget",
                        "premium_models": None,
                    }
                ),
            ):
                with patch(
                    "codemie.enterprise.litellm.proxy_router.get_category_budget_id",
                    return_value="cli-budget",
                ):
                    with patch("codemie.enterprise.litellm.proxy_router.check_user_budget") as mock_check_user_budget:
                        result = await _resolve_budget_attribution_stream(
                            body_bytes=b"{}",
                            user=user,
                            request_info=request_info,
                        )

        assert await _collect_stream(result) == b"{}"
        mock_check_user_budget.assert_called_once_with(
            username="user@example.com",
            budget_id="platform-budget",
            user_id="user-1",
        )
        assert request_info["litellm_customer_id"] == "user@example.com"

    @pytest.mark.asyncio
    async def test_non_premium_cli_request_uses_cli_budget(self):
        """Non-premium CLI proxy requests should use the dedicated CLI budget."""
        from codemie.enterprise.litellm.proxy_router import _resolve_budget_attribution_stream

        user = MagicMock()
        user.id = "user-1"
        user.username = "user@example.com"
        request_info = {
            "llm_model": "gpt-4.1-mini",
            "session_id": "session-123",
            "request_id": "request-456",
            "client_type": "codemie-cli",
            CODEMIE_CLI: "codemie-cli/1.2.3",
        }

        with patch("codemie.enterprise.litellm.proxy_router.get_premium_username", return_value=None):
            with patch(
                "codemie.enterprise.litellm.proxy_router.budget_service.get_all_category_budget_ids_for_request",
                new=AsyncMock(
                    return_value={
                        "platform": "platform-budget",
                        "cli": "cli-budget",
                        "premium_models": None,
                    }
                ),
            ):
                with patch(
                    "codemie.enterprise.litellm.proxy_router.get_category_budget_id",
                    return_value="cli-budget",
                ):
                    with patch("codemie.enterprise.litellm.proxy_router.check_user_budget") as mock_check_user_budget:
                        result = await _resolve_budget_attribution_stream(
                            body_bytes=b"{}",
                            user=user,
                            request_info=request_info,
                        )

        assert await _collect_stream(result) == b"{}"
        mock_check_user_budget.assert_called_once_with(
            username="user@example.com_codemie_cli",
            budget_id="cli-budget",
            user_id="user-1",
        )
        assert request_info["litellm_customer_id"] == "user@example.com_codemie_cli"

    @pytest.mark.asyncio
    async def test_web_project_runtime_resolves_platform_category(self):
        """Web project requests must resolve project runtime against the platform category."""
        from codemie.enterprise.litellm.proxy_router import _resolve_budget_attribution_stream

        user = MagicMock()
        user.id = "user-1"
        user.username = "user@example.com"
        # No header: the request runs on the user's default project, which the attribution resolver re-derives.
        user.project_names = ["project-a"]
        user.admin_project_names = []
        user.default_project = "project-a"
        request_info = {
            "llm_model": "gpt-4.1-mini",
            "session_id": "session-123",
            "request_id": "request-456",
            "client_type": "web",
            CODEMIE_CLI: "",
            PROJECT: "project-a",
        }

        with patch("codemie.enterprise.litellm.proxy_router.get_premium_username", return_value=None):
            with patch(
                "codemie.enterprise.litellm.proxy_router.budget_service.get_all_category_budget_ids_for_request",
                new=AsyncMock(
                    return_value={
                        "platform": "platform-budget",
                        "cli": "cli-budget",
                        "premium_models": None,
                    }
                ),
            ):
                with patch(
                    "codemie.enterprise.litellm.proxy_router._probe_project_budget_scopes",
                    new=AsyncMock(return_value={BudgetCategory.PLATFORM}),
                ):
                    with patch(
                        "codemie.enterprise.litellm.proxy_router._resolve_project_budget_runtime",
                        new=AsyncMock(return_value=None),
                    ) as mock_resolve_runtime:
                        with patch(
                            "codemie.enterprise.litellm.proxy_router.get_category_budget_id",
                            return_value="cli-budget",
                        ):
                            with patch("codemie.enterprise.litellm.proxy_router.check_user_budget"):
                                result = await _resolve_budget_attribution_stream(
                                    body_bytes=b"{}",
                                    user=user,
                                    request_info=request_info,
                                )

        assert await _collect_stream(result) == b"{}"
        mock_resolve_runtime.assert_awaited_once()
        assert mock_resolve_runtime.await_args.kwargs["category"] == BudgetCategory.PLATFORM

    @pytest.mark.asyncio
    async def test_resolved_user_credentials_skip_budget_customer_id(self):
        """Resolved user credentials are treated as own credentials and skip the budget customer id."""
        from codemie.enterprise.litellm.proxy_router import _resolve_budget_attribution_stream

        user = MagicMock()
        user.id = "user-1"
        user.username = "user@example.com"
        request_info = {"llm_model": "gpt-4.1-mini", "session_id": "session-123", "request_id": "request-456"}
        user_credentials = ResolvedLiteLLMUserCredentials(
            credentials=LiteLLMCredentials(api_key="sk-user", url=""),
            setting_id="setting-1",
            alias="personal-key",
        )

        result = await _resolve_budget_attribution_stream(
            body_bytes=b"{}",
            user=user,
            request_info=request_info,
            user_credentials=user_credentials,
        )

        assert await _collect_stream(result) == b"{}"
        assert "litellm_customer_id" not in request_info

    @pytest.mark.asyncio
    async def test_bypass_mode_with_personal_credentials_passes_through_body(self):
        """In bypass mode (personal user credentials), body is passed through unchanged — no project runtime consulted."""
        from codemie.enterprise.litellm.proxy_router import _resolve_budget_attribution_stream

        user = MagicMock()
        user.id = "user-1"
        user.username = "user@example.com"
        request_info = {
            "llm_model": "gpt-4",
            "project": "my-project",
            "budget_provider_api_key": "sk-project-key",
            "budget_provider_base_url": "https://proxy.example.com",
        }
        user_credentials = ResolvedLiteLLMUserCredentials(
            credentials=LiteLLMCredentials(api_key="sk-user", url=""),
            setting_id="setting-1",
            alias="personal-key",
        )

        with patch(
            "codemie.enterprise.litellm.proxy_router._resolve_project_budget_runtime",
            new_callable=AsyncMock,
        ) as mock_runtime:
            result = await _resolve_budget_attribution_stream(
                body_bytes=b"{}",
                user=user,
                request_info=request_info,
                user_credentials=user_credentials,
            )

        assert await _collect_stream(result) == b"{}"
        mock_runtime.assert_not_called()
        assert "litellm_customer_id" not in request_info
        assert request_info.get("budget_provider_api_key") == "sk-project-key"
        assert request_info.get("budget_provider_base_url") == "https://proxy.example.com"

    @pytest.mark.asyncio
    async def test_bypass_stream_strips_end_user_fields(self):
        from codemie.enterprise.litellm.proxy_router import _resolve_budget_attribution_stream

        user = MagicMock()
        user.id = "user-1"
        user.username = "user@example.com"
        user_credentials = ResolvedLiteLLMUserCredentials(
            credentials=LiteLLMCredentials(api_key="sk-user", url=""),
            setting_id="setting-1",
            alias="personal-key",
        )
        body = {"model": "gpt-4", "metadata": {"user_id": "client-chosen", "trace": "t"}}

        stream = await _resolve_budget_attribution_stream(
            body_bytes=json.dumps(body).encode(),
            user=user,
            request_info={"llm_model": "gpt-4", "project": "my-project"},
            user_credentials=user_credentials,
        )

        forwarded = json.loads(await _collect_stream(stream))
        assert forwarded == {"model": "gpt-4", "metadata": {"trace": "t"}}

    @pytest.mark.asyncio
    async def test_normal_routing_body_is_byte_identical(self):
        from codemie.enterprise.litellm.proxy_router import _resolve_budget_attribution_stream

        user = MagicMock()
        user.username = "user@example.com"
        request_info = {"llm_model": "claude-opus-4", "session_id": "session-123", "request_id": "request-456"}
        body_bytes = (
            b'{"model": "claude-opus-4", "user": "u", "safety_identifier": "s", '
            b'"metadata": {"user_id": "u"}, "litellm_metadata": {"user": "u"}}'
        )

        with (
            patch(
                "codemie.enterprise.litellm.proxy_router.get_premium_username",
                return_value="user@example.com_codemie_premium_models",
            ),
            patch("codemie.enterprise.litellm.proxy_router.get_category_budget_id", return_value="premium_models"),
            patch("codemie.enterprise.litellm.proxy_router.check_user_budget"),
        ):
            stream = await _resolve_budget_attribution_stream(
                body_bytes=body_bytes,
                user=user,
                request_info=request_info,
            )

        assert await _collect_stream(stream) == body_bytes

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "mode", [RuntimeBudgetMode.PROJECT_BUDGET_WITH_MEMBER_TRACKING, RuntimeBudgetMode.PROJECT_BUDGET_PROJECT_ONLY]
    )
    async def test_a_call_billed_to_a_project_budget_records_its_category_for_the_attribution_header(self, mode):
        """Without it the header carries no identity, and the row is attributed only if its customer key parses."""
        from codemie.enterprise.litellm.proxy_router import (
            SPEND_ATTRIBUTION_CATEGORY,
            _resolve_budget_attribution_stream,
        )

        user = MagicMock()
        user.id = "user-1"
        user.username = "user@example.com"
        request_info = {
            "llm_model": "gpt-4.1-mini",
            "request_id": "request-456",
            "client_type": "codemie-cli",
            CODEMIE_CLI: "",
            PROJECT: "project-a",
        }
        runtime = SimpleNamespace(
            headers={"x-litellm-customer-id": "codemie:project:project-a:category:cli:user:user-1"}
        )

        with (
            patch("codemie.enterprise.litellm.proxy_router.get_premium_username", return_value=None),
            patch(
                "codemie.enterprise.litellm.proxy_router.budget_service.get_all_category_budget_ids_for_request",
                new=AsyncMock(return_value={"platform": None, "cli": None, "premium_models": None}),
            ),
            patch(
                "codemie.enterprise.litellm.proxy_router._probe_project_budget_scopes",
                new=AsyncMock(return_value={BudgetCategory.CLI}),
            ),
            patch(
                "codemie.enterprise.litellm.proxy_router._resolve_project_budget_runtime",
                new=AsyncMock(return_value=runtime),
            ),
            patch(
                "codemie.enterprise.litellm.proxy_router.select_runtime_budget_mode",
                return_value=SimpleNamespace(mode=mode),
            ),
            patch("codemie.enterprise.litellm.proxy_router._stream_body_bytes"),
        ):
            await _resolve_budget_attribution_stream(body_bytes=b"{}", user=user, request_info=request_info)

        assert request_info[SPEND_ATTRIBUTION_CATEGORY] == BudgetCategory.CLI.value

    @pytest.mark.asyncio
    async def test_project_runtime_stream_passes_body_and_sets_customer_id(self):
        from codemie.enterprise.litellm.runtime_budget_selection import RuntimeBudgetMode

        user = MagicMock()
        user.id = "user-123"
        user.username = "someone"
        request_info = {}
        project_runtime = MagicMock()
        project_runtime.headers = {"x-litellm-customer-id": "member-ref-1"}

        with patch(
            "codemie.enterprise.litellm.proxy_router.select_runtime_budget_mode",
            return_value=MagicMock(mode=RuntimeBudgetMode.PROJECT_BUDGET_WITH_MEMBER_TRACKING),
        ):
            stream = await _create_project_runtime_body_stream(
                body_bytes=b'{"model": "gpt-4"}',
                user=user,
                request_info=request_info,
                category=BudgetCategory.PLATFORM,
                llm_model="gpt-4",
                project_name="my-project",
                project_runtime=project_runtime,
            )

        assert request_info["litellm_customer_id"] == "member-ref-1"
        assert await _collect_stream(stream) == b'{"model": "gpt-4"}'

    @pytest.mark.asyncio
    async def test_project_runtime_without_customer_header_raises(self):
        from codemie.enterprise.litellm.runtime_budget_selection import RuntimeBudgetMode

        user = MagicMock()
        user.id = "user-123"
        user.username = "someone"
        project_runtime = MagicMock()
        project_runtime.headers = {"x-other": "value"}

        with patch(
            "codemie.enterprise.litellm.proxy_router.select_runtime_budget_mode",
            return_value=MagicMock(mode=RuntimeBudgetMode.PROJECT_BUDGET_WITH_MEMBER_TRACKING),
        ):
            with pytest.raises(RuntimeError, match="no runtime user"):
                await _create_project_runtime_body_stream(
                    body_bytes=b"{}",
                    user=user,
                    request_info={},
                    category=BudgetCategory.PLATFORM,
                    llm_model="gpt-4",
                    project_name="my-project",
                    project_runtime=project_runtime,
                )


class TestParseUsageWithCost:
    """Test _parse_usage_with_cost function."""

    @pytest.mark.asyncio
    async def test_parse_usage_with_cost_success(self):
        """Test the parsed usage, including a settled cost, is returned unchanged."""
        from codemie.enterprise.litellm.proxy_router import _parse_usage_with_cost

        response_content = b'{"usage": {"prompt_tokens": 100, "completion_tokens": 50}}'

        with patch("codemie.enterprise.litellm.proxy_router.parse_usage_from_response") as mock_parse:
            mock_parse.return_value = {
                "input_tokens": 100,
                "output_tokens": 50,
                "cached_tokens": 0,
                "money_spent": 2.0,
                "cached_tokens_money_spent": 0.0,
            }

            result = await _parse_usage_with_cost(
                response_content=response_content,
                llm_model="gpt-4",
                is_streaming=False,
            )

        assert result["input_tokens"] == 100
        assert result["output_tokens"] == 50
        assert result["money_spent"] == 2.0
        # No local price table is fetched or handed over: this is the LiteLLM path, so the
        # cost is read off the response and never re-priced here.
        assert "cost_config" not in mock_parse.call_args.kwargs
        assert "cost_calculator" not in mock_parse.call_args.kwargs

    @pytest.mark.asyncio
    async def test_parse_usage_forwards_unsettled_cost_untouched(self):
        """Test an unsettled cost stays an absence instead of being filled in locally."""
        from codemie.enterprise.litellm.proxy_router import _parse_usage_with_cost

        response_content = b'{"usage": {"prompt_tokens": 100, "completion_tokens": 50}}'

        with patch("codemie.enterprise.litellm.proxy_router.parse_usage_from_response") as mock_parse:
            mock_parse.return_value = {
                "input_tokens": 100,
                "output_tokens": 50,
                "cached_tokens": 0,
                "money_spent": None,
                "cached_tokens_money_spent": 0.0,
            }

            result = await _parse_usage_with_cost(
                response_content=response_content,
                llm_model="claude-sonnet-5",
                is_streaming=True,
            )

        assert result["money_spent"] is None
        # Tokens are final at this point and must not be lost with the figure.
        assert result["input_tokens"] == 100
        assert result["output_tokens"] == 50

    @pytest.mark.asyncio
    async def test_parse_usage_without_enterprise_package_reports_unknown_cost(self):
        """Test the enterprise-absent fallback admits it knows nothing about the cost.

        Zero would claim the call was free; this deployment simply cannot answer.
        """
        from codemie.enterprise.litellm.proxy_router import _parse_usage_with_cost

        with patch("codemie.enterprise.litellm.proxy_router.parse_usage_from_response", None):
            result = await _parse_usage_with_cost(
                response_content=b'{"usage": {"prompt_tokens": 100}}',
                llm_model="gpt-4",
                is_streaming=False,
            )

        assert result["money_spent"] is None
        assert result["input_tokens"] == 0

    @pytest.mark.asyncio
    async def test_parse_usage_marks_litellm_cache_key_response_as_cache_hit(self):
        """LiteLLM's cache-key response header indicates a whole-response cache hit."""
        from codemie.enterprise.litellm.proxy_router import _parse_usage_with_cost

        with patch("codemie.enterprise.litellm.proxy_router.parse_usage_from_response") as mock_parse:
            mock_parse.return_value = {
                "input_tokens": 100,
                "output_tokens": 50,
                "cached_tokens": 0,
                "money_spent": 0.0,
                "cached_tokens_money_spent": 0.0,
            }

            result = await _parse_usage_with_cost(
                response_content=b'{"usage": {"prompt_tokens": 100, "completion_tokens": 50}}',
                llm_model="gpt-4",
                is_streaming=True,
                response_headers={"x-litellm-cache-key": "cache-key-hash"},
            )

        assert result["cache_hit"] is True


class TestStreamingResponseWithUsageTracking:
    """Test _streaming_response_with_usage_tracking function."""

    @pytest.mark.asyncio
    async def test_streaming_with_usage_tracking(self):
        """Test streaming response with usage tracking."""
        from codemie.core.routing_info import RoutingInfo
        from codemie.enterprise.litellm.proxy_router import _streaming_response_with_usage_tracking

        # Create mock response
        mock_response = MagicMock()
        mock_response.status_code = 200
        mock_response.headers = httpx.Headers({"content-type": "text/event-stream"})

        # Mock streaming chunks
        async def mock_iter():
            yield b'data: {"choices": [{"delta": {"content": "Hello"}}]}\n\n'
            yield b'data: {"choices": [{"delta": {"content": " World"}}]}\n\n'
            yield b'data: [DONE]\n\n'

        mock_response.aiter_raw = mock_iter
        mock_response.aclose = AsyncMock()

        mock_user = MagicMock()
        mock_user.id = "user-123"

        request_info = {
            "session_id": "session-123",
            "request_id": "request-456",
        }

        mock_background_tasks = MagicMock()
        router_session = MagicMock()
        router_session.routing_info.return_value = RoutingInfo()

        with patch("codemie.enterprise.litellm.proxy_router.config") as mock_config:
            mock_config.LLM_PROXY_TRACK_USAGE = True
            with patch("codemie.enterprise.litellm.proxy_router._parse_usage_with_cost") as mock_parse:
                mock_parse.return_value = {
                    "input_tokens": 10,
                    "output_tokens": 5,
                    "cached_tokens": 0,
                    "money_spent": 0.5,
                    "cached_tokens_money_spent": 0.0,
                }

                chunks = []
                async for chunk in _streaming_response_with_usage_tracking(
                    downstream_response=mock_response,
                    user=mock_user,
                    endpoint="/v1/chat/completions",
                    request_info=request_info,
                    llm_model="gpt-4",
                    background_tasks=mock_background_tasks,
                    router_session=router_session,
                ):
                    chunks.append(chunk)

        # Verify all chunks were yielded
        assert len(chunks) == 3
        # Verify usage tracking was added as background task
        mock_background_tasks.add_task.assert_called_once()

    @pytest.mark.asyncio
    async def test_streaming_no_usage_when_zero_tokens(self):
        """Test streaming doesn't track usage when no tokens used."""
        from codemie.core.routing_info import RoutingInfo
        from codemie.enterprise.litellm.proxy_router import _streaming_response_with_usage_tracking

        mock_response = MagicMock()
        mock_response.status_code = 200
        mock_response.headers = httpx.Headers({"content-type": "text/event-stream"})

        async def mock_iter():
            yield b'data: [DONE]\n\n'

        mock_response.aiter_raw = mock_iter
        mock_response.aclose = AsyncMock()

        mock_user = MagicMock()
        request_info = {}
        mock_background_tasks = MagicMock()
        router_session = MagicMock()
        router_session.routing_info.return_value = RoutingInfo()

        with patch("codemie.enterprise.litellm.proxy_router.config") as mock_config:
            mock_config.LLM_PROXY_TRACK_USAGE = True
            with patch("codemie.enterprise.litellm.proxy_router._parse_usage_with_cost") as mock_parse:
                mock_parse.return_value = {
                    "input_tokens": 0,
                    "output_tokens": 0,
                    "cached_tokens": 0,
                    "money_spent": 0.0,
                    "cached_tokens_money_spent": 0.0,
                }

                chunks = []
                async for chunk in _streaming_response_with_usage_tracking(
                    downstream_response=mock_response,
                    user=mock_user,
                    endpoint="/v1/chat/completions",
                    request_info=request_info,
                    llm_model="gpt-4",
                    background_tasks=mock_background_tasks,
                    router_session=router_session,
                ):
                    chunks.append(chunk)

        # Should not track usage when no tokens
        mock_background_tasks.add_task.assert_not_called()

    @pytest.mark.asyncio
    async def test_routing_metric_added_when_routing_info_provided(self):
        """RoutingMonitoringService.send_routing_metric is added to background_tasks when the
        decide()-time RoutingInfo is threaded through the streaming path."""
        from codemie.core.routing_info import RoutingInfo
        from codemie.enterprise.litellm.proxy_router import _streaming_response_with_usage_tracking
        from codemie.service.monitoring.routing_monitoring_service import RoutingMonitoringService

        mock_response = MagicMock()
        mock_response.status_code = 200
        mock_response.headers = httpx.Headers({"content-type": "text/event-stream"})

        async def mock_iter():
            yield b'data: {"choices": [{"delta": {"content": "Hi"}}]}\n\n'
            yield b'data: [DONE]\n\n'

        mock_response.aiter_raw = mock_iter
        mock_response.aclose = AsyncMock()

        mock_user = MagicMock()
        router_session = MagicMock()
        router_session.routing_info.return_value = RoutingInfo(
            routed_model="haiku", tier="efficient", classifier_cost_usd=0.0001
        )
        mock_background_tasks = MagicMock()

        with patch("codemie.enterprise.litellm.proxy_router.config") as mock_config:
            mock_config.LLM_PROXY_TRACK_USAGE = True
            with patch("codemie.enterprise.litellm.proxy_router._parse_usage_with_cost") as mock_parse:
                mock_parse.return_value = {
                    "input_tokens": 10,
                    "output_tokens": 5,
                    "cached_tokens": 0,
                    "money_spent": 0.001,
                    "cached_tokens_money_spent": 0.0,
                }
                async for _ in _streaming_response_with_usage_tracking(
                    downstream_response=mock_response,
                    user=mock_user,
                    endpoint="/v1/chat/completions",
                    request_info={"session_id": "s1", "request_id": "r1"},
                    llm_model="haiku",
                    background_tasks=mock_background_tasks,
                    router_session=router_session,
                ):
                    pass

        # find add_task calls for send_routing_metric
        routing_calls = [
            c
            for c in mock_background_tasks.add_task.call_args_list
            if c.args and c.args[0] == RoutingMonitoringService.send_routing_metric
        ]
        assert len(routing_calls) == 1

    @pytest.mark.asyncio
    async def test_routing_metric_not_added_when_no_routing_info(self):
        """No routing metric background task when routing_info is None and no LiteLLM router headers."""
        from codemie.core.routing_info import RoutingInfo
        from codemie.enterprise.litellm.proxy_router import _streaming_response_with_usage_tracking
        from codemie.service.monitoring.routing_monitoring_service import RoutingMonitoringService

        mock_response = MagicMock()
        mock_response.status_code = 200
        mock_response.headers = httpx.Headers({"content-type": "text/event-stream"})

        async def mock_iter():
            yield b'data: [DONE]\n\n'

        mock_response.aiter_raw = mock_iter
        mock_response.aclose = AsyncMock()
        mock_user = MagicMock()
        router_session = MagicMock()
        router_session.routing_info.return_value = RoutingInfo()
        mock_background_tasks = MagicMock()

        with patch("codemie.enterprise.litellm.proxy_router.config") as mock_config:
            mock_config.LLM_PROXY_TRACK_USAGE = True
            with patch("codemie.enterprise.litellm.proxy_router._parse_usage_with_cost") as mock_parse:
                mock_parse.return_value = {
                    "input_tokens": 10,
                    "output_tokens": 5,
                    "cached_tokens": 0,
                    "money_spent": 0.001,
                    "cached_tokens_money_spent": 0.0,
                }
                async for _ in _streaming_response_with_usage_tracking(
                    downstream_response=mock_response,
                    user=mock_user,
                    endpoint="/v1/chat/completions",
                    request_info={},
                    llm_model="gpt-4",
                    background_tasks=mock_background_tasks,
                    router_session=router_session,
                ):
                    pass

        routing_calls = [
            c
            for c in mock_background_tasks.add_task.call_args_list
            if c.args and c.args[0] == RoutingMonitoringService.send_routing_metric
        ]
        assert len(routing_calls) == 0

    def test_routing_metric_carries_run_id_from_spend_logs_header(self):
        from codemie.core.routing_info import RoutingInfo
        from codemie.enterprise.litellm.proxy_router import _queue_routing_metric
        from codemie.service.monitoring.routing_monitoring_service import RoutingMonitoringService
        from codemie.service.spend.spend_logs_metadata import KEY_RUN_ID, SPEND_LOGS_METADATA_HEADER

        mock_request = MagicMock()
        mock_request.headers = Headers({"content-type": "application/json"})
        request_info = {"session_id": "s1", "request_id": "r1"}
        mock_background_tasks = MagicMock()

        with patch("codemie.enterprise.litellm.proxy_router.litellm_context") as mock_context:
            mock_context.get.side_effect = LookupError()
            headers = _prepare_proxy_headers(mock_request, request_info=request_info, user=MagicMock(id="u1"))

        header_run_id = json.loads(headers[SPEND_LOGS_METADATA_HEADER])[KEY_RUN_ID]

        _queue_routing_metric(
            proxy_routing=RoutingInfo(routed_model="haiku", tier="efficient"),
            user=MagicMock(),
            session_id="s1",
            request_info=request_info,
            request_id="r1",
            endpoint="/v1/chat/completions",
            background_tasks=mock_background_tasks,
        )

        mock_background_tasks.add_task.assert_called_once()
        call = mock_background_tasks.add_task.call_args
        assert call.args[0] == RoutingMonitoringService.send_routing_metric
        assert call.kwargs["llm_run_id"] == header_run_id

    @pytest.mark.parametrize(
        "request_info, expected",
        [
            pytest.param(
                {
                    "project": "alice@example.com",
                    "spend_attribution_project": "team-a",
                    "budget_fallback_from": "team-a",
                    "budget_fallback_kind": "personal",
                },
                "team-a",
                id="personal_pays_for_a_named_project",
            ),
            pytest.param({}, "", id="no_project"),
        ],
    )
    def test_routing_metric_names_the_reported_project(self, request_info, expected):
        from codemie.core.routing_info import RoutingInfo
        from codemie.enterprise.litellm.proxy_router import _queue_routing_metric

        mock_background_tasks = MagicMock()

        _queue_routing_metric(
            proxy_routing=RoutingInfo(routed_model="haiku", tier="efficient"),
            user=MagicMock(),
            session_id="s1",
            request_info=request_info,
            request_id="r1",
            endpoint="/v1/chat/completions",
            background_tasks=mock_background_tasks,
        )

        call = mock_background_tasks.add_task.call_args
        assert call.kwargs["project"] == expected
        assert call.kwargs["budget_fallback_from"] == request_info.get("budget_fallback_from")
        assert call.kwargs["budget_fallback_kind"] == request_info.get("budget_fallback_kind")

    @pytest.mark.asyncio
    async def test_finalize_stream_usage_tracking_uses_router_session_routing_info(self):
        """_finalize_stream_usage_tracking builds the analytics routing record entirely from
        router_session.routing_info(response_headers) — including counterfactual_model,
        which is router-owned state by the time routing_info() runs, not resolved here."""
        from codemie.core.routing_info import RoutingInfo
        from codemie.service.monitoring.routing_monitoring_service import RoutingMonitoringService

        mock_response = MagicMock()
        mock_response.status_code = 200
        mock_response.headers = httpx.Headers({"content-type": "text/event-stream", "x-litellm-cache-hit": "true"})
        mock_background_tasks = MagicMock()
        router_session = MagicMock()
        router_session.routing_info.return_value = RoutingInfo(
            routed_model="gpt-5.6-luna-2026-07-09",
            requested_model="gpt-smart-router",
            routing_family="litellm",
            tier="simple",
            routing_tier_raw="SIMPLE",
            routing_cost_known=True,
            counterfactual_model="gpt-5.6-terra-2026-07-09",
            classifier_cost_usd=0.0005,
        )

        with (
            patch(
                "codemie.enterprise.litellm.proxy_router._parse_usage_with_cost", new_callable=AsyncMock
            ) as mock_parse,
            patch(
                "codemie.enterprise.litellm.proxy_router.calculate_token_cost",
                return_value=(0.002, 0.0, 0.0),
            ),
        ):
            mock_parse.return_value = {
                "input_tokens": 10,
                "output_tokens": 5,
                "cached_tokens": 0,
                "money_spent": 0.001,
                "cached_tokens_money_spent": 0.0,
                "cache_hit": True,
            }
            await _finalize_stream_usage_tracking(
                downstream_response=mock_response,
                user=MagicMock(),
                endpoint="/v1/chat/completions",
                request_info={},
                llm_model="gpt-smart-router",
                background_tasks=mock_background_tasks,
                buffer=bytearray(),
                session_id="s1",
                request_id="r1",
                router_session=router_session,
            )

        router_session.routing_info.assert_called_once()
        routing_calls = [
            call
            for call in mock_background_tasks.add_task.call_args_list
            if call.args and call.args[0] == RoutingMonitoringService.send_routing_metric
        ]
        assert len(routing_calls) == 1
        routing = routing_calls[0].kwargs["routing"]
        assert routing.requested_model == "gpt-smart-router"
        assert routing.routing_family == "litellm"
        assert routing.tier == "simple"
        assert routing.counterfactual_model == "gpt-5.6-terra-2026-07-09"
        assert routing.routed_input_tokens == 10
        assert routing.routed_output_tokens == 5
        assert routing.routed_cached_tokens == 0
        assert routing.routed_cache_creation_tokens == 0
        assert routing.routed_total_tokens == 15
        assert routing.routed_cache_hit is True
        # cache hit: classifier_cost_usd is zeroed and re-pricing is skipped (see
        # _apply_proxy_counterfactual_costs)
        assert routing.classifier_cost_usd == 0.0
        assert routing.original_cost_usd == 0.0
        assert routing.estimated_max_cost_usd == 0.0
        assert routing.potential_savings_usd == 0.0


class TestApplyProxyCounterfactualCosts:
    """The routing cost fields the Routing Summary and Routing Paths tables read from Elasticsearch."""

    LUNA = "gpt-5.6-luna-2026-07-09"
    TERRA = "gpt-5.6-terra-2026-07-09"

    @staticmethod
    def _routing(**overrides):
        from codemie.core.routing_info import RoutingInfo

        fields = {
            "routed_model": TestApplyProxyCounterfactualCosts.LUNA,
            "counterfactual_model": TestApplyProxyCounterfactualCosts.TERRA,
            "tier": "simple",
            "classifier_cost_usd": 0.0005,
        } | overrides
        return RoutingInfo(**fields)

    @staticmethod
    def _usage(**overrides) -> dict:
        return {
            "input_tokens": 10,
            "output_tokens": 5,
            "cached_tokens": 0,
            "cache_creation_tokens": 0,
            "money_spent": None,
            "cache_hit": False,
        } | overrides

    @classmethod
    def _apply(cls, routing, usage, prices):
        def price(*, llm_model, **_):
            return prices[llm_model], 0.0, 0.0

        with (
            patch("codemie.enterprise.litellm.proxy_router.calculate_token_cost", side_effect=price) as mock_price,
            patch("codemie.enterprise.litellm.proxy_router.llm_service.get_model_cost"),
        ):
            return _apply_proxy_counterfactual_costs(routing, usage), mock_price

    def test_an_unsettled_call_cost_is_priced_locally_for_the_routing_figures(self):
        result, _ = self._apply(self._routing(), self._usage(), {self.LUNA: 0.001, self.TERRA: 0.004})

        assert result.original_cost_usd == pytest.approx(0.0015)
        assert result.estimated_max_cost_usd == 0.004
        assert result.potential_savings_usd == pytest.approx(0.0025)

    def test_a_settled_call_cost_is_used_as_is_and_not_priced_again(self):
        result, mock_price = self._apply(
            self._routing(), self._usage(money_spent=0.002), {self.LUNA: 99.0, self.TERRA: 0.004}
        )

        assert [call.kwargs["llm_model"] for call in mock_price.call_args_list] == [self.TERRA]
        assert result.original_cost_usd == pytest.approx(0.0025)

    def test_the_top_tier_uses_the_locally_priced_actual_as_its_estimate(self):
        result, _ = self._apply(self._routing(tier="complex"), self._usage(), {self.LUNA: 0.004})

        assert result.estimated_max_cost_usd == 0.004
        assert result.potential_savings_usd == pytest.approx(-0.0005)

    def test_a_cache_hit_is_free_and_nothing_is_priced_for_the_actual(self):
        result, mock_price = self._apply(
            self._routing(), self._usage(cache_hit=True), {self.LUNA: 99.0, self.TERRA: 99.0}
        )

        assert result.original_cost_usd == 0.0
        assert result.estimated_max_cost_usd == 0.0
        assert result.potential_savings_usd == 0.0
        assert [call.kwargs["llm_model"] for call in mock_price.call_args_list] == [self.LUNA]

    def test_a_response_with_no_usage_stamps_nothing_rather_than_a_zero_cost(self):
        routing = self._routing()

        result, mock_price = self._apply(
            routing, self._usage(input_tokens=0, output_tokens=0), {self.LUNA: 0.0, self.TERRA: 0.0}
        )

        assert result is routing
        mock_price.assert_not_called()

    def test_a_model_that_cannot_be_priced_leaves_the_routing_unchanged(self):
        routing = self._routing()

        with (
            patch("codemie.enterprise.litellm.proxy_router.calculate_token_cost", side_effect=KeyError("model")),
            patch("codemie.enterprise.litellm.proxy_router.llm_service.get_model_cost"),
        ):
            result = _apply_proxy_counterfactual_costs(routing, self._usage())

        assert result is routing

    def test_routing_without_a_counterfactual_model_is_left_alone(self):
        routing = self._routing(counterfactual_model=None)

        result, mock_price = self._apply(routing, self._usage(), {})

        assert result is routing
        mock_price.assert_not_called()


class TestProxyToLLMProxy:
    """Test _proxy_to_llm_proxy main orchestrator."""

    @pytest.mark.asyncio
    async def test_proxy_success_streaming(self):
        """Test successful proxy with streaming response."""

        # Create mock request
        mock_request = MagicMock()
        mock_request.method = "POST"
        mock_request.headers = Headers(
            {
                HEADER_CODEMIE_CLIENT: "cli",
                HEADER_CODEMIE_CLI_MODEL: "gpt-4",
            }
        )
        mock_request.body = AsyncMock(return_value=b'{"messages": [], "model": "gpt-4"}')

        async def mock_stream():
            yield b'{"messages": []}'

        # Create mock user
        mock_user = MagicMock()
        mock_user.id = "user-123"
        mock_user.username = "testuser"

        # Create mock background tasks
        mock_background_tasks = MagicMock()

        # Create mock downstream response
        mock_downstream_response = MagicMock()
        mock_downstream_response.status_code = 200
        mock_downstream_response.headers = httpx.Headers({"content-type": "application/json"})

        async def mock_iter():
            yield b'{"choices": []}'

        mock_downstream_response.aiter_raw = mock_iter

        # Mock dependencies
        with patch("codemie.enterprise.litellm.proxy_router.is_litellm_enabled", return_value=True):
            with patch(
                "codemie.enterprise.litellm.proxy_router._resolve_budget_attribution_stream",
                new_callable=AsyncMock,
            ) as mock_inject:
                mock_inject.return_value = mock_stream()
                with patch("codemie.enterprise.litellm.proxy_router._prepare_proxy_headers") as mock_prepare:
                    mock_prepare.return_value = {"Authorization": "Bearer test"}
                    with patch("codemie.enterprise.litellm.proxy_router.get_llm_proxy_client") as mock_get_client:
                        mock_client = MagicMock()
                        mock_client.build_request.return_value = MagicMock()
                        mock_client.send = AsyncMock(return_value=mock_downstream_response)
                        mock_get_client.return_value = mock_client
                        with patch("codemie.enterprise.litellm.proxy_router.config") as mock_config:
                            mock_config.LLM_PROXY_TIMEOUT = 300
                            mock_config.LLM_PROXY_TRACK_USAGE = False
                            with patch("codemie.core.models.Application.find_by_id", return_value=MagicMock()):
                                result = await _proxy_to_llm_proxy(
                                    request=mock_request,
                                    user=mock_user,
                                    endpoint="/v1/chat/completions",
                                    background_tasks=mock_background_tasks,
                                )

        # Verify response
        assert result is not None
        # Verify metrics were tracked
        assert mock_background_tasks.add_task.called

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("method", "endpoint", "charges_budget"),
        [
            pytest.param("GET", "/v1/models", False, id="models_list"),
            pytest.param("GET", "/models", False, id="models_list_without_version"),
            pytest.param("GET", "/v1/health", False, id="health"),
            pytest.param("GET", "/health", False, id="health_without_version"),
            pytest.param("POST", "/v1/messages/count_tokens", False, id="anthropic_token_count"),
            pytest.param("POST", "/messages/count_tokens", False, id="anthropic_token_count_without_version"),
            pytest.param("POST", "/v1/models/gemini-2.5-flash:countTokens", False, id="gemini_token_count"),
            pytest.param("POST", "/v1/chat/completions", True, id="chat"),
            pytest.param("POST", "/v1/models/gemini-2.5-flash:generateContent", True, id="gemini_generate"),
        ],
    )
    async def test_only_budget_charging_endpoints_reach_the_personal_charge_guard(
        self, method, endpoint, charges_budget
    ):
        class StopAfterBudgetStream(Exception):
            pass

        mock_request = MagicMock()
        mock_request.method = method
        mock_request.headers = Headers({HEADER_CODEMIE_CLIENT: "cli"})
        mock_request.body = AsyncMock(return_value=b'{"messages": [], "model": "gpt-4"}')
        mock_user = MagicMock()
        mock_user.id = "user-123"
        mock_user.username = "testuser"

        with (
            patch("codemie.enterprise.litellm.proxy_router.is_litellm_enabled", return_value=True),
            patch("codemie.enterprise.litellm.proxy_router.resolve_litellm_user_credentials", return_value=None),
            patch(
                "codemie.enterprise.litellm.proxy_router._resolve_budget_attribution_stream",
                new=AsyncMock(side_effect=StopAfterBudgetStream),
            ) as budget_stream,
            pytest.raises(StopAfterBudgetStream),
        ):
            await _proxy_to_llm_proxy(
                request=mock_request, user=mock_user, endpoint=endpoint, background_tasks=MagicMock()
            )

        assert budget_stream.call_args.kwargs["charges_budget"] is charges_budget

    @pytest.mark.asyncio
    async def test_proxy_refused_redirect_closes_upstream_before_502(self):
        """A refused upstream redirect closes the upstream response, then answers 502."""
        mock_request = MagicMock()
        mock_request.method = "POST"
        mock_request.headers = Headers({HEADER_CODEMIE_CLIENT: "cli", HEADER_CODEMIE_CLI_MODEL: "gpt-4"})
        mock_request.body = AsyncMock(return_value=b'{"messages": [], "model": "gpt-4"}')
        mock_user = MagicMock()
        mock_user.id = "user-123"
        mock_user.username = "testuser"

        downstream = MagicMock()
        downstream.status_code = 302
        downstream.headers = httpx.Headers({"location": "https://elsewhere.example/v1"})
        downstream.aclose = AsyncMock()
        caller = ProxyCaller(user=mock_user, request_info={}, refuse_redirects=True)

        async def mock_stream():
            yield b"{}"

        with (
            patch("codemie.enterprise.litellm.proxy_router.is_litellm_enabled", return_value=True),
            patch(
                "codemie.enterprise.litellm.proxy_router._resolve_budget_attribution_stream",
                new_callable=AsyncMock,
                return_value=mock_stream(),
            ),
            patch("codemie.enterprise.litellm.proxy_router._prepare_proxy_headers", return_value={"a": "b"}),
            patch("codemie.enterprise.litellm.proxy_router.get_llm_proxy_client") as mock_get_client,
            patch("codemie.enterprise.litellm.proxy_router.config") as mock_config,
            patch("codemie.core.models.Application.find_by_id", return_value=MagicMock()),
        ):
            mock_client = MagicMock()
            mock_client.build_request.return_value = MagicMock()
            mock_client.send = AsyncMock(return_value=downstream)
            mock_get_client.return_value = mock_client
            mock_config.LLM_PROXY_TIMEOUT = 300
            mock_config.LLM_PROXY_TRACK_USAGE = False
            result = await _proxy_to_llm_proxy(
                request=mock_request,
                caller=caller,
                endpoint="/v1/chat/completions",
                background_tasks=MagicMock(),
            )

        downstream.aclose.assert_awaited_once()
        assert result.status_code == 502
        assert UPSTREAM_REDIRECT_REFUSED in result.body.decode()

    @pytest.mark.asyncio
    async def test_proxy_resolves_user_credentials_without_header(self):
        """Proxy should resolve user credentials from backend settings without an integration header."""

        mock_request = MagicMock()
        mock_request.method = "POST"
        mock_request.headers = Headers({HEADER_CODEMIE_CLIENT: "cli", HEADER_CODEMIE_CLI_MODEL: "gpt-4"})
        mock_request.body = AsyncMock(return_value=b'{"messages": [], "model": "gpt-4"}')
        mock_user = MagicMock()
        mock_user.id = "user-123"
        mock_user.username = "user@example.com"
        mock_user.default_project = None
        background_tasks = MagicMock()
        user_credentials = ResolvedLiteLLMUserCredentials(
            credentials=LiteLLMCredentials(api_key="sk-user", url=""),
            setting_id="setting-1",
            alias="personal-key",
        )
        downstream = MagicMock()
        downstream.status_code = 200
        downstream.headers = httpx.Headers({"content-type": "application/json"})

        async def mock_iter():
            yield b'{"choices": []}'

        downstream.aiter_raw = mock_iter

        with (
            patch("codemie.enterprise.litellm.proxy_router.is_litellm_enabled", return_value=True),
            patch(
                "codemie.enterprise.litellm.proxy_router.resolve_litellm_user_credentials",
                return_value=user_credentials,
            ) as mock_resolve,
            patch(
                "codemie.enterprise.litellm.proxy_router._resolve_budget_attribution_stream",
                new_callable=AsyncMock,
            ) as mock_body,
            patch("codemie.enterprise.litellm.proxy_router._prepare_proxy_headers") as mock_headers,
            patch("codemie.enterprise.litellm.proxy_router.get_llm_proxy_client") as mock_client_factory,
            patch("codemie.enterprise.litellm.proxy_router.config") as mock_config,
            patch("codemie.core.models.Application.find_by_id", return_value=MagicMock()),
        ):

            async def body_stream():
                yield b"{}"

            mock_body.return_value = body_stream()
            mock_headers.return_value = {"Authorization": "Bearer sk-user"}
            mock_client = MagicMock()
            mock_client.build_request.return_value = MagicMock()
            mock_client.send = AsyncMock(return_value=downstream)
            mock_client_factory.return_value = mock_client
            mock_config.LLM_PROXY_TIMEOUT = 300
            mock_config.LLM_PROXY_TRACK_USAGE = False

            await _proxy_to_llm_proxy(
                request=mock_request,
                user=mock_user,
                endpoint="/v1/chat/completions",
                background_tasks=background_tasks,
            )

        mock_resolve.assert_called_once_with(
            user_id="user-123",
            username="user@example.com",
            project_name="user@example.com",
            llm_model="gpt-4",
        )
        mock_body.assert_called_once()
        assert mock_body.call_args.kwargs["user_credentials"] is user_credentials
        mock_headers.assert_called_once()
        assert mock_headers.call_args.kwargs["user_credentials"] is user_credentials

    @pytest.mark.asyncio
    async def test_proxy_response_headers_include_counterfactual_for_litellm_auto_router(self):
        """A LiteLLM auto-router response (CodeMie's own decide() never ran — LiteLLMRouter.decide
        always returns None) must still carry x-codemie-routing-counterfactual-model on the
        client-facing HTTP headers, read from the resolved LiteLLMRouter's own router-owned
        counterfactual_model — not just on the internal analytics event
        (_finalize_stream_usage_tracking already covers that path)."""
        from codemie.configs.llm_config import LiteLLMRouterConfig, LLMModel

        mock_request = MagicMock()
        mock_request.method = "POST"
        mock_request.headers = Headers({HEADER_CODEMIE_CLIENT: "cli", HEADER_CODEMIE_CLI_MODEL: "gpt-smart-router"})
        mock_request.body = AsyncMock(return_value=b'{"messages": [], "model": "gpt-smart-router"}')
        mock_user = MagicMock()
        mock_user.id = "user-123"
        mock_user.username = "testuser"
        mock_background_tasks = MagicMock()

        downstream = MagicMock()
        downstream.status_code = 200
        downstream.headers = httpx.Headers(
            {
                "content-type": "application/json",
                "x-litellm-router-tier": "SIMPLE",
                "x-litellm-router-routed-model": "gpt-5.6-luna-2026-07-09",
                "x-litellm-router-model-name": "gpt-smart-router",
            }
        )

        async def mock_iter():
            yield b'{"choices": []}'

        downstream.aiter_raw = mock_iter

        with (
            patch("codemie.enterprise.litellm.proxy_router.is_litellm_enabled", return_value=True),
            patch(
                "codemie.enterprise.litellm.proxy_router._resolve_budget_attribution_stream",
                new_callable=AsyncMock,
            ) as mock_body,
            patch("codemie.enterprise.litellm.proxy_router._prepare_proxy_headers") as mock_prepare,
            patch("codemie.enterprise.litellm.proxy_router.get_llm_proxy_client") as mock_get_client,
            patch("codemie.enterprise.litellm.proxy_router.config") as mock_config,
            patch("codemie.service.llm_service.llm_service.llm_service") as mock_llm_service,
            patch("codemie.core.models.Application.find_by_id", return_value=MagicMock()),
        ):

            async def body_stream():
                yield b"{}"

            mock_body.return_value = body_stream()
            mock_prepare.return_value = {"Authorization": "Bearer test"}
            mock_client = MagicMock()
            mock_client.build_request.return_value = MagicMock()
            mock_client.send = AsyncMock(return_value=downstream)
            mock_get_client.return_value = mock_client
            mock_config.LLM_PROXY_TIMEOUT = 300
            mock_config.LLM_PROXY_TRACK_USAGE = False
            mock_llm_service.is_router_model.return_value = False
            mock_llm_service.get_model_details.return_value = LLMModel(
                base_name="gpt-smart-router",
                deployment_name="gpt-smart-router",
                enabled=True,
                litellm_router=LiteLLMRouterConfig(counterfactual_model="gpt-5.6-terra-2026-07-09"),
            )

            result = await _proxy_to_llm_proxy(
                request=mock_request,
                user=mock_user,
                endpoint="/v1/chat/completions",
                background_tasks=mock_background_tasks,
            )

        assert result.headers["x-codemie-routing-counterfactual-model"] == "gpt-5.6-terra-2026-07-09"

    @pytest.mark.asyncio
    async def test_proxy_disabled(self):
        """Test proxy when LiteLLM is disabled."""

        mock_request = MagicMock()
        mock_request.headers = Headers({})
        mock_request.body = AsyncMock(return_value=b"{}")
        mock_user = MagicMock()
        mock_background_tasks = MagicMock()

        with patch("codemie.enterprise.litellm.proxy_router.is_litellm_enabled", return_value=False):
            with patch("codemie.enterprise.litellm.proxy_router.config") as mock_config:
                mock_config.LLM_PROXY_ENABLED = False

                with patch("codemie.core.models.Application.find_by_id", return_value=MagicMock()):
                    with pytest.raises(HTTPException) as exc_info:
                        await _proxy_to_llm_proxy(
                            request=mock_request,
                            user=mock_user,
                            endpoint="/v1/chat/completions",
                            background_tasks=mock_background_tasks,
                        )

        assert exc_info.value.status_code == 400
        assert "not available" in exc_info.value.detail

    @pytest.mark.asyncio
    async def test_proxy_connection_error(self):
        """Test proxy when connection to LiteLLM fails."""

        mock_request = MagicMock()
        mock_request.method = "POST"
        mock_request.headers = Headers(
            {
                HEADER_CODEMIE_CLI_MODEL: "gpt-4",
            }
        )
        mock_request.body = AsyncMock(return_value=b'{"messages": [], "model": "gpt-4"}')

        async def mock_stream():
            yield b'{"messages": []}'

        mock_user = MagicMock()
        mock_user.id = "user-123"
        mock_user.username = "testuser"

        mock_background_tasks = MagicMock()

        with patch("codemie.enterprise.litellm.proxy_router.is_litellm_enabled", return_value=True):
            with patch(
                "codemie.enterprise.litellm.proxy_router._resolve_budget_attribution_stream",
                new_callable=AsyncMock,
            ) as mock_inject:
                mock_inject.return_value = mock_stream()
                with patch("codemie.enterprise.litellm.proxy_router._prepare_proxy_headers") as mock_prepare:
                    mock_prepare.return_value = {"Authorization": "Bearer test"}
                    with patch("codemie.enterprise.litellm.proxy_router.get_llm_proxy_client") as mock_get_client:
                        mock_client = MagicMock()
                        mock_client.build_request.return_value = MagicMock()
                        mock_client.send = AsyncMock(side_effect=httpx.RequestError("Connection failed"))
                        mock_get_client.return_value = mock_client
                        with patch("codemie.enterprise.litellm.proxy_router.config") as mock_config:
                            mock_config.LLM_PROXY_TIMEOUT = 300

                            with patch("codemie.core.models.Application.find_by_id", return_value=MagicMock()):
                                result = await _proxy_to_llm_proxy(
                                    request=mock_request,
                                    user=mock_user,
                                    endpoint="/v1/chat/completions",
                                    background_tasks=mock_background_tasks,
                                )

        # Should return error response
        assert result.status_code == 503
        # Should still track error metrics
        assert mock_background_tasks.add_task.called


def _integration_row(**overrides) -> MagicMock:
    from codemie_tools.base.models import CredentialTypes

    fields = {
        "id": "integration-1",
        "alias": "personal-integration",
        "credential_type": CredentialTypes.LITE_LLM,
        "setting_type": "user",
        "user_id": "user-1",
        "project_name": "project-a",
        "is_global": False,
    }
    fields.update(overrides)
    row = MagicMock()
    for name, value in fields.items():
        setattr(row, name, value)
    row.credential_values = []
    row.credential.side_effect = {"api_key": "sk-integration", "url": ""}.get
    return row


async def _proxy_with_integration_header(user, integration_id, *, row=None, lookup_error=None, project_header=None):
    from codemie.core.exceptions import ExtendedHTTPException

    headers = {HEADER_CODEMIE_CLIENT: "cli", HEADER_CODEMIE_CLI_MODEL: "gpt-4"}
    if integration_id is not None:
        headers[HEADER_CODEMIE_INTEGRATION] = integration_id
    if project_header is not None:
        headers[HEADER_CODEMIE_CLI_PROJECT] = project_header
    mock_request = MagicMock()
    mock_request.method = "POST"
    mock_request.headers = Headers(headers)
    mock_request.body = AsyncMock(return_value=b'{"messages": [], "model": "gpt-4"}')
    downstream = MagicMock()
    downstream.status_code = 200
    downstream.headers = httpx.Headers({"content-type": "application/json"})

    async def mock_iter():
        yield b'{"choices": []}'

    downstream.aiter_raw = mock_iter
    by_id_effect = lookup_error if lookup_error is not None else (None if row is not None else KeyError("missing"))

    with (
        patch("codemie.enterprise.litellm.proxy_router.is_litellm_enabled", return_value=True),
        patch(
            "codemie.rest_api.models.settings.Settings.get_by_id", return_value=row, side_effect=by_id_effect
        ) as by_id,
        patch(
            "codemie.enterprise.litellm.proxy_router.resolve_litellm_user_credentials", return_value=None
        ) as mock_resolve,
        patch(
            "codemie.enterprise.litellm.proxy_router._resolve_budget_attribution_stream",
            new_callable=AsyncMock,
        ) as mock_body,
        patch("codemie.enterprise.litellm.proxy_router._prepare_proxy_headers") as mock_headers,
        patch("codemie.enterprise.litellm.proxy_router.get_llm_proxy_client") as mock_client_factory,
        patch("codemie.enterprise.litellm.proxy_router.config") as mock_config,
        patch("codemie.enterprise.litellm.proxy_router.logger") as mock_logger,
        patch("codemie.enterprise.litellm.proxy_router._authorize_project_header", new_callable=AsyncMock),
    ):

        async def body_stream():
            yield b"{}"

        mock_body.return_value = body_stream()
        mock_headers.return_value = {"Authorization": "Bearer test"}
        mock_client = MagicMock()
        mock_client.build_request.return_value = MagicMock()
        mock_client.send = AsyncMock(return_value=downstream)
        mock_client_factory.return_value = mock_client
        mock_config.LLM_PROXY_TIMEOUT = 300
        mock_config.LLM_PROXY_TRACK_USAGE = False
        outcome = SimpleNamespace(
            error=None, resolve=mock_resolve, body=mock_body, client=mock_client, by_id=by_id, logger=mock_logger
        )
        try:
            await _proxy_to_llm_proxy(
                request=mock_request,
                user=user,
                endpoint="/v1/chat/completions",
                background_tasks=MagicMock(),
            )
        except ExtendedHTTPException as exc:
            outcome.error = exc
    return outcome


class TestIntegrationHeader:
    @pytest.fixture(autouse=True)
    def _isolated(self, monkeypatch):
        from codemie.configs import config
        from codemie.enterprise.litellm.credentials import clear_litellm_user_credentials_cache

        monkeypatch.setattr(config, "ENV", "development")
        clear_litellm_user_credentials_cache()
        yield
        clear_litellm_user_credentials_cache()

    @staticmethod
    def _member():
        from codemie.rest_api.security.user import User

        return User(id="user-1", username="user@example.com", default_project="project-a", project_names=["project-a"])

    @staticmethod
    def _assert_rejected(outcome, code, message):
        assert outcome.error is not None
        assert outcome.error.code == code
        assert outcome.error.message == message
        outcome.resolve.assert_not_called()
        outcome.body.assert_not_called()
        outcome.client.send.assert_not_called()

    def _assert_denied(self, outcome):
        self._assert_rejected(outcome, 403, "Access to the integration is denied")
        assert outcome.error.details == "The integration in the request does not exist or you cannot use it."
        assert outcome.error.help == (
            "Use your own LiteLLM integration for this project, or remove codeMieIntegration from your CLI profile."
        )

    @pytest.mark.parametrize(
        ("row", "reason"),
        [
            (_integration_row(user_id="user-2"), "not_owned"),
            (_integration_row(user_id="user-2", project_name="project-b", is_global=True), "not_owned"),
            (_integration_row(setting_type="project"), "not_user_scope"),
            (_integration_row(setting_type="project", is_global=True), "not_user_scope"),
            (
                _integration_row(setting_type="project", alias="codemie:project:project-a:category:platform"),
                "not_user_scope",
            ),
            (None, "not_found"),
        ],
        ids=[
            "other_users_integration",
            "other_users_global_integration",
            "project_integration",
            "global_project_integration",
            "budget_key",
            "missing",
        ],
    )
    @pytest.mark.parametrize("project_header", ["project-a", None])
    @pytest.mark.asyncio
    async def test_foreign_integration_is_rejected_with_one_answer(self, row, reason, project_header):
        outcome = await _proxy_with_integration_header(
            self._member(), "integration-1", row=row, project_header=project_header
        )

        self._assert_denied(outcome)
        message = outcome.logger.warning.call_args.args[0]
        assert "proxy_integration_access_denied" in message
        assert "user_id='user-1'" in message
        assert f"reason={reason}" in message
        assert "integration_id='integration-1'" in message

    @pytest.mark.asyncio
    async def test_integration_id_over_length_cap_is_rejected_without_lookup(self):
        outcome = await _proxy_with_integration_header(self._member(), "a" * 500, row=_integration_row(id="a" * 500))

        self._assert_denied(outcome)
        outcome.by_id.assert_not_called()
        message = outcome.logger.warning.call_args.args[0]
        assert "reason=not_found" in message
        assert repr("a" * 200) in message
        assert "a" * 201 not in message

    @pytest.mark.asyncio
    async def test_own_integration_of_another_project_names_both_projects(self):
        outcome = await _proxy_with_integration_header(
            self._member(), "integration-1", row=_integration_row(project_name="project-b"), project_header="project-a"
        )

        self._assert_rejected(outcome, 403, "The integration belongs to another project")
        assert outcome.error.details == (
            "Your integration belongs to project 'project-b', but the request runs under project 'project-a'."
        )
        assert "you must be a member of it" in outcome.error.help
        assert "reason=project_mismatch" in outcome.logger.warning.call_args.args[0]

    @pytest.mark.parametrize(
        ("row", "project_header"),
        [
            (_integration_row(), "project-a"),
            (_integration_row(project_name="project-b", is_global=True), "project-a"),
            (_integration_row(project_name="Project-A"), "project-a"),
            (_integration_row(project_name="project-b"), None),
        ],
        ids=["own_in_project", "own_global", "project_casing", "no_project_named"],
    )
    @pytest.mark.asyncio
    async def test_own_integration_is_used(self, row, project_header):
        outcome = await _proxy_with_integration_header(
            self._member(), "integration-1", row=row, project_header=project_header
        )

        assert outcome.error is None
        outcome.resolve.assert_not_called()
        assert outcome.body.call_args.kwargs["user_credentials"].credentials.api_key == "sk-integration"
        outcome.client.send.assert_called_once()

    @pytest.mark.parametrize("failure", ["empty", "undecryptable"])
    @pytest.mark.asyncio
    async def test_own_integration_with_an_unusable_key_is_rejected(self, failure):
        row = _integration_row()
        decrypt_error = None
        if failure == "empty":
            row.credential.side_effect = {"api_key": "", "url": ""}.get
        else:
            decrypt_error = ValueError("sk-secret")

        with patch(
            "codemie.service.settings.settings.SettingsService._decrypt_fields",
            side_effect=decrypt_error,
            return_value=[],
        ):
            outcome = await _proxy_with_integration_header(self._member(), "integration-1", row=row)

        self._assert_rejected(outcome, 400, "The key of your LiteLLM integration is missing or unreadable")
        assert "sk-secret" not in outcome.logger.warning.call_args.args[0]

    @pytest.mark.parametrize(
        ("owner_id", "setting_type"),
        [("user-2", "user"), ("admin-1", "project")],
        ids=["other_users_integration", "project_integration"],
    )
    @pytest.mark.asyncio
    async def test_admin_gets_no_exemption(self, owner_id, setting_type):
        from codemie.rest_api.security.user import User

        admin = User(id="admin-1", username="admin@example.com", is_admin=True, default_project="project-a")
        assert admin.is_admin

        outcome = await _proxy_with_integration_header(
            admin, "integration-1", row=_integration_row(user_id=owner_id, setting_type=setting_type)
        )

        self._assert_denied(outcome)

    @pytest.mark.asyncio
    async def test_admin_naming_a_project_they_are_not_in_learns_which_project_was_used(self):
        from codemie.rest_api.security.user import User

        admin = User(id="admin-1", username="admin@example.com", is_admin=True, default_project="project-a")

        outcome = await _proxy_with_integration_header(
            admin,
            "integration-1",
            row=_integration_row(user_id="admin-1", project_name="project-x"),
            project_header="project-x",
        )

        self._assert_rejected(outcome, 403, "The integration belongs to another project")
        assert "'project-x'" in outcome.error.details
        assert "'project-a'" in outcome.error.details

    @pytest.mark.asyncio
    async def test_unavailable_database_is_a_retryable_error(self):
        from sqlalchemy.exc import TimeoutError as PoolTimeoutError

        outcome = await _proxy_with_integration_header(
            self._member(), "integration-1", lookup_error=PoolTimeoutError("pool exhausted")
        )

        self._assert_rejected(outcome, 503, "Integration check is temporarily unavailable")
        assert "exception_type=TimeoutError" in outcome.logger.warning.call_args.args[0]
        assert "pool exhausted" not in "".join(traceback.format_exception(outcome.error))

    @pytest.mark.asyncio
    async def test_blank_project_header_is_refused_before_the_integration_is_looked_up(self):
        outcome = await _proxy_with_integration_header(
            self._member(), "integration-1", row=_integration_row(), project_header="   "
        )

        assert outcome.error.code == 400
        outcome.by_id.assert_not_called()
        outcome.client.send.assert_not_called()

    @pytest.mark.asyncio
    async def test_unexpected_lookup_error_propagates(self):
        with pytest.raises(RuntimeError, match="bug"):
            await _proxy_with_integration_header(self._member(), "integration-1", lookup_error=RuntimeError("bug"))

    @pytest.mark.asyncio
    async def test_no_header_uses_the_default_lookup(self):
        outcome = await _proxy_with_integration_header(self._member(), None)

        assert outcome.error is None
        outcome.by_id.assert_not_called()
        outcome.resolve.assert_called_once()
        outcome.client.send.assert_called_once()


_PERSONAL_CREDENTIALS = ResolvedLiteLLMUserCredentials(
    credentials=LiteLLMCredentials(api_key="sk-user", url=""), setting_id="setting-1", alias="personal-key"
)
_PROJECT_CREDENTIALS = ResolvedLiteLLMUserCredentials(
    credentials=LiteLLMCredentials(api_key="sk-premium", url=""),
    setting_id="setting-2",
    alias="premium-key",
    is_personal=False,
)


async def _proxy_with_content_type(content_types: list[str], user_credentials):
    from codemie.core.exceptions import ExtendedHTTPException

    mock_request = MagicMock()
    mock_request.method = "POST"
    named_headers = [(HEADER_CODEMIE_CLIENT, "cli"), (HEADER_CODEMIE_CLI_MODEL, "gpt-4")]
    content_type_headers = [("content-type", value) for value in content_types]
    mock_request.headers = Headers(
        raw=[(name.lower().encode(), value.encode()) for name, value in named_headers + content_type_headers]
    )
    mock_request.body = AsyncMock(return_value=b"model=gpt-4&user=someone-else")
    mock_user = MagicMock()
    mock_user.id = "user-123"
    mock_user.username = "user@example.com"
    mock_user.default_project = None
    downstream = MagicMock()
    downstream.status_code = 200
    downstream.headers = httpx.Headers({"content-type": "application/json"})

    async def mock_iter():
        yield b'{"choices": []}'

    downstream.aiter_raw = mock_iter

    with (
        patch("codemie.enterprise.litellm.proxy_router.is_litellm_enabled", return_value=True),
        patch(
            "codemie.enterprise.litellm.proxy_router.resolve_litellm_user_credentials",
            return_value=user_credentials,
        ),
        patch(
            "codemie.enterprise.litellm.proxy_router._resolve_budget_attribution_stream",
            new_callable=AsyncMock,
        ) as mock_body,
        patch("codemie.enterprise.litellm.proxy_router._prepare_proxy_headers") as mock_headers,
        patch("codemie.enterprise.litellm.proxy_router.get_llm_proxy_client") as mock_client_factory,
        patch("codemie.enterprise.litellm.proxy_router.config") as mock_config,
        patch("codemie.core.models.Application.find_by_id", return_value=MagicMock()),
    ):

        async def body_stream():
            yield b"{}"

        mock_body.return_value = body_stream()
        mock_headers.return_value = {"Authorization": "Bearer sk-user"}
        mock_client = MagicMock()
        mock_client.build_request.return_value = MagicMock()
        mock_client.send = AsyncMock(return_value=downstream)
        mock_client_factory.return_value = mock_client
        mock_config.LLM_PROXY_TIMEOUT = 300
        mock_config.LLM_PROXY_TRACK_USAGE = False
        try:
            await _proxy_to_llm_proxy(
                request=mock_request,
                user=mock_user,
                endpoint="/v1/chat/completions",
                background_tasks=MagicMock(),
            )
        except ExtendedHTTPException as error:
            return mock_client, error
    return mock_client, None


class TestOwnKeyFormBodyRejection:
    @pytest.mark.parametrize(
        "content_types",
        [
            ["application/x-www-form-urlencoded"],
            ["Multipart/Form-Data; boundary=----abc"],
            ["application/json", "application/x-www-form-urlencoded"],
            ["application/x-www-form-urlencoded", "application/json"],
        ],
        ids=["urlencoded", "multipart", "form_after_json", "form_before_json"],
    )
    @pytest.mark.asyncio
    async def test_own_key_form_body_is_rejected(self, content_types):
        mock_client, error = await _proxy_with_content_type(content_types, _PERSONAL_CREDENTIALS)

        assert error is not None
        assert error.code == 400
        mock_client.send.assert_not_called()

    @pytest.mark.parametrize(
        ("content_type", "user_credentials"),
        [
            ("application/x-www-form-urlencoded", None),
            ("multipart/form-data; boundary=x", _PROJECT_CREDENTIALS),
            ("application/json", _PERSONAL_CREDENTIALS),
        ],
        ids=["normal_routing_form", "non_personal_key_form", "own_key_json"],
    )
    @pytest.mark.asyncio
    async def test_other_requests_are_forwarded(self, content_type, user_credentials):
        mock_client, error = await _proxy_with_content_type([content_type], user_credentials)

        assert error is None
        mock_client.send.assert_called_once()


class TestCreateProxyEndpoint:
    """Test _create_proxy_endpoint factory function."""

    @pytest.mark.asyncio
    async def test_create_simple_endpoint(self):
        """Test creating endpoint without path parameters."""
        from codemie.enterprise.litellm.proxy_router import _create_proxy_endpoint

        endpoint = "/v1/chat/completions"
        handler = _create_proxy_endpoint(endpoint)

        # Verify handler is a function
        assert callable(handler)

        # Mock dependencies
        mock_request = MagicMock()
        mock_background_tasks = MagicMock()
        mock_caller = MagicMock()

        with patch("codemie.enterprise.litellm.proxy_router._proxy_to_llm_proxy") as mock_proxy:
            mock_proxy.return_value = MagicMock()

            await handler(
                request=mock_request,
                background_tasks=mock_background_tasks,
                caller=mock_caller,
            )

        # Verify proxy was called with correct endpoint
        mock_proxy.assert_called_once()
        assert mock_proxy.call_args.kwargs["endpoint"] == endpoint

    def test_create_endpoint_with_path_params(self):
        """Test creating endpoint with path parameters extracts params correctly."""
        from codemie.enterprise.litellm.proxy_router import _create_proxy_endpoint
        import inspect

        # Test with single path parameter
        endpoint = "/v1/models/{model_name}:generateContent"
        handler = _create_proxy_endpoint(endpoint)

        # Verify handler is a function
        assert callable(handler)

        # Verify function signature includes the path parameter
        sig = inspect.signature(handler)
        params = list(sig.parameters.keys())
        assert "request" in params
        assert "background_tasks" in params
        assert "model_name" in params  # Path parameter should be in signature
        assert "caller" in params

    def test_create_endpoint_with_multiple_path_params(self):
        """Test creating endpoint with multiple path parameters."""
        from codemie.enterprise.litellm.proxy_router import _create_proxy_endpoint
        import inspect

        # Test with multiple path parameters
        endpoint = "/v1beta/models/{model_name}:streamGenerateContent"
        handler = _create_proxy_endpoint(endpoint)

        # Verify handler is a function
        assert callable(handler)

        # Verify function signature
        sig = inspect.signature(handler)
        params = list(sig.parameters.keys())
        assert "model_name" in params


class TestRegisterProxyEndpoints:
    """Test register_proxy_endpoints function."""

    def test_register_when_disabled(self):
        """Test registration skipped when LiteLLM disabled."""
        with patch("codemie.enterprise.litellm.proxy_router.is_litellm_enabled", return_value=False):
            with patch("codemie.enterprise.litellm.proxy_router.proxy_router") as mock_router:
                register_proxy_endpoints()

                # Should not register any endpoints
                mock_router.add_api_route.assert_not_called()

    def test_register_when_enabled(self):
        """Test registration when LiteLLM enabled."""
        mock_endpoints = [
            {"path": "/v1/chat/completions", "methods": ["POST"]},
            {"path": "/v1/embeddings", "methods": ["POST"]},
            {"path": "/v1/models", "methods": ["GET"]},
        ]

        with patch("codemie.enterprise.litellm.proxy_router.is_litellm_enabled", return_value=True):
            with patch("codemie.enterprise.litellm.proxy_router.config") as mock_config:
                mock_config.LITE_LLM_PROXY_ENDPOINTS = mock_endpoints
                with patch("codemie.enterprise.litellm.proxy_router.proxy_router") as mock_router:
                    register_proxy_endpoints()

                    # Should register all endpoints
                    assert mock_router.add_api_route.call_count == 3

    def test_registered_user_routes_resolve_the_caller_with_user_proxy_caller(self):
        """Authentication and project authorization of the user routes ride on this one dependency."""
        import inspect

        from codemie.enterprise.litellm.proxy_router import user_proxy_caller

        mock_endpoints = [{"path": "/v1/chat/completions", "methods": ["POST"]}, {"path": "/v1/models/{model_id}"}]
        with patch("codemie.enterprise.litellm.proxy_router.is_litellm_enabled", return_value=True):
            with patch("codemie.enterprise.litellm.proxy_router.config") as mock_config:
                mock_config.LITE_LLM_PROXY_ENDPOINTS = mock_endpoints
                with patch("codemie.enterprise.litellm.proxy_router.proxy_router") as mock_router:
                    register_proxy_endpoints()

        handlers = [c.kwargs["endpoint"] for c in mock_router.add_api_route.call_args_list]
        assert len(handlers) == 2
        for handler in handlers:
            assert inspect.signature(handler).parameters["caller"].default.dependency is user_proxy_caller

    @pytest.mark.asyncio
    async def test_user_proxy_caller_checks_version_and_authorizes_the_project(self):
        module = importlib.import_module("codemie.enterprise.litellm.proxy_router")

        request = MagicMock()
        request.headers = Headers({HEADER_CODEMIE_CLI_PROJECT: "not-mine"})
        user = MagicMock()
        refused = HTTPException(status_code=403, detail="Forbidden")
        with (
            patch.object(module, "_check_cli_version") as check,
            patch.object(module, "_validate_project_header") as validate,
            patch.object(module, "_extract_request_info", return_value={PROJECT: "not-mine"}),
            patch.object(module, "_authorize_project_header", new=AsyncMock(side_effect=refused)) as authorize,
        ):
            with pytest.raises(HTTPException) as raised:
                await module.user_proxy_caller(request, user)

        assert raised.value.status_code == 403
        check.assert_called_once_with(request)
        validate.assert_called_once_with(request.headers, user)
        authorize.assert_awaited_once_with(request.headers, {PROJECT: "not-mine"}, user)

    def test_register_with_invalid_config(self):
        """Test registration with invalid endpoint config."""
        mock_endpoints = [
            {"path": "/v1/chat/completions", "methods": ["POST"]},
            {"methods": ["POST"]},  # Missing path
            "invalid",  # Not a dict
        ]

        with patch("codemie.enterprise.litellm.proxy_router.is_litellm_enabled", return_value=True):
            with patch("codemie.enterprise.litellm.proxy_router.config") as mock_config:
                mock_config.LITE_LLM_PROXY_ENDPOINTS = mock_endpoints
                with patch("codemie.enterprise.litellm.proxy_router.proxy_router") as mock_router:
                    register_proxy_endpoints()

                    # Should only register valid endpoint
                    assert mock_router.add_api_route.call_count == 1

    def test_register_with_error(self):
        """Test registration handles errors gracefully."""
        mock_endpoints = [
            {"path": "/v1/chat/completions", "methods": ["POST"]},
        ]

        with patch("codemie.enterprise.litellm.proxy_router.is_litellm_enabled", return_value=True):
            with patch("codemie.enterprise.litellm.proxy_router.config") as mock_config:
                mock_config.LITE_LLM_PROXY_ENDPOINTS = mock_endpoints
                with patch("codemie.enterprise.litellm.proxy_router.proxy_router") as mock_router:
                    mock_router.add_api_route.side_effect = Exception("Registration failed")

                    # Should not raise exception
                    register_proxy_endpoints()

                    # Should have attempted registration
                    mock_router.add_api_route.assert_called_once()


# LiteLLM's budget_exceeded refusals. The End User shape is the recorded sample in
# TestBuildPremiumBudgetErrorBody; the project-budget and key-budget shapes below are ASSUMED (modelled on it)
# and are to be swapped for recorded ones once captured on the stand.
_END_USER_BUDGET_BODY = (
    b'{"error":{"message":"ExceededBudget: End User=user@example.com_premium_models over budget.'
    b' Spend=300.16, Budget=300.0","type":"budget_exceeded","param":null,"code":"400"}}'
)
# ASSUMED shape (not recorded): project budget refusal.
_PROJECT_BUDGET_BODY = (
    b'{"error":{"message":"Budget has been exceeded! Project=project-a Current cost: 120.5, Max budget: 100.0",'
    b'"type":"budget_exceeded","param":null,"code":"400"}}'
)
# ASSUMED shape (not recorded): key budget refusal.
_KEY_BUDGET_BODY = (
    b'{"error":{"message":"Budget has been exceeded! Current cost: 12.5, Max budget: 10.0",'
    b'"type":"budget_exceeded","param":null,"code":"400"}}'
)
_PREMIUM_REWRITE_BODY = (
    b'{"error": {"message": "Your budget for premium models (opus) has been exceeded.",'
    b' "type": "budget_exceeded", "param": null, "code": "400"}}'
)


class TestIsBudgetExceeded:
    @pytest.mark.parametrize(
        "body,expected",
        [
            (_END_USER_BUDGET_BODY, True),
            (_PROJECT_BUDGET_BODY, True),
            (_KEY_BUDGET_BODY, True),
            (_PREMIUM_REWRITE_BODY, True),
            (b"not json at all", False),
            (b"", False),
            (b'["budget_exceeded"]', False),
            (b'{"error":"budget_exceeded"}', False),
            (b'{"detail":"x"}', False),
            (b'{"error":{"message":"Authentication Error","type":"auth_error","code":"401"}}', False),
            (b'{"error":{"message":"Rate limit","type":"rate_limit_error","code":"429"}}', False),
            (b'{"error":{"message":"boom","type":"internal_server_error","code":"500"}}', False),
        ],
    )
    def test_is_budget_exceeded(self, body, expected):
        assert is_budget_exceeded(body) is expected


class TestSpendScopeRecorded:
    @staticmethod
    def _user():
        user = MagicMock()
        user.id = "user-1"
        user.username = "user@example.com"
        return user

    @pytest.mark.asyncio
    async def test_personal_credentials_bypass_records_user(self):
        request_info = {"llm_model": "gpt-4.1", "project_name": "project-a"}
        with patch("codemie.enterprise.litellm.proxy_router._resolve_bypass_mode_stream", return_value="s"):
            await _resolve_budget_attribution_stream(
                body_bytes=b"{}",
                user=self._user(),
                request_info=request_info,
                user_credentials=SimpleNamespace(is_personal=True, alias="k"),
            )
        assert request_info[SPEND_SCOPE] == "user"

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "premium_username,expected", [("user@example.com_premium_models", "premium"), (None, "user")]
    )
    async def test_global_exit_records_premium_or_user(self, premium_username, expected):
        request_info = {"llm_model": "gpt-4.1", "session_id": "s", "request_id": "r"}
        with patch("codemie.enterprise.litellm.proxy_router.get_premium_username", return_value=premium_username):
            with patch("codemie.enterprise.litellm.proxy_router.get_category_budget_id", return_value="premium_models"):
                with patch("codemie.enterprise.litellm.proxy_router.check_user_budget"):
                    await _resolve_budget_attribution_stream(
                        body_bytes=b"{}", user=self._user(), request_info=request_info
                    )
        assert request_info[SPEND_SCOPE] == expected

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "category,expected",
        [(BudgetCategory.PREMIUM_MODELS, "premium"), (BudgetCategory.CLI, "project")],
    )
    async def test_project_exit_records_premium_or_project(self, category, expected):
        pr = importlib.import_module("codemie.enterprise.litellm.proxy_router")

        request_info = {"llm_model": "gpt-4.1", pr.PROJECT: "project-a"}
        with (
            patch.object(pr.budget_service, "get_all_category_budget_ids_for_request", new=AsyncMock(return_value={})),
            patch.object(pr, "_apply_budget_attribution", new=AsyncMock(return_value=MagicMock())),
            patch.object(pr, "_runtime_steps", return_value=["project-a"]),
            patch.object(pr, "_runtime_step_availability", new=AsyncMock(return_value=MagicMock())),
            patch.object(pr, "_resolve_tracking_identity", return_value=(category, "u", None, "gpt-4.1")),
            patch.object(pr, "_resolve_step_runtime", new=AsyncMock(return_value=MagicMock())),
            patch.object(pr, "_record_paying_step"),
            patch.object(pr, "_create_project_runtime_body_stream", new=AsyncMock(return_value="s")),
        ):
            await _resolve_budget_attribution_stream(body_bytes=b"{}", user=self._user(), request_info=request_info)
        assert request_info[SPEND_SCOPE] == expected

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "category,username,expected",
        [
            (BudgetCategory.CLI, "", None),
            (BudgetCategory.CLI, "   ", None),
            (BudgetCategory.CLI, "u", "user"),
            (BudgetCategory.PREMIUM_MODELS, "", "premium"),
        ],
    )
    async def test_global_exit_records_user_only_with_a_customer_id(self, category, username, expected):
        pr = importlib.import_module("codemie.enterprise.litellm.proxy_router")

        request_info = {"llm_model": "gpt-4.1"}
        with (
            patch.object(pr.budget_service, "get_all_category_budget_ids_for_request", new=AsyncMock(return_value={})),
            patch.object(pr, "_apply_budget_attribution", new=AsyncMock(return_value=MagicMock())),
            patch.object(pr, "_runtime_steps", return_value=[]),
            patch.object(pr, "_runtime_step_availability", new=AsyncMock(return_value=MagicMock())),
            patch.object(pr, "_resolve_tracking_identity", return_value=(category, username, None, "gpt-4.1")),
            patch.object(pr, "_resolve_step_runtime", new=AsyncMock(return_value=None)),
            patch.object(pr, "_flag_personal_budget_fallback"),
            patch.object(pr, "_create_global_budget_body_stream", new=AsyncMock(return_value="s")),
        ):
            await _resolve_budget_attribution_stream(body_bytes=b"{}", user=self._user(), request_info=request_info)
        assert request_info[SPEND_SCOPE] == expected


class TestBuildPremiumBudgetErrorBody:
    """Tests for _build_premium_budget_error_body."""

    _BUDGET_EXCEEDED_BODY = (
        b'{"error":{"message":"ExceededBudget: End User=user@example.com_premium_models over budget.'
        b' Spend=300.16, Budget=300.0","type":"budget_exceeded","param":null,"code":"400"}}'
    )

    def _patch_config(self, budget_name: str = "premium_models", aliases: list | None = None):
        """Patch config for premium budget tests."""
        from codemie.enterprise.litellm import proxy_router

        return patch.object(
            proxy_router.config,
            "__class__",
            proxy_router.config.__class__,
        )

    def test_returns_none_when_budget_name_empty(self):
        with patch("codemie.enterprise.litellm.proxy_router.config") as mock_cfg:
            mock_cfg.LITELLM_PREMIUM_MODELS_BUDGET_NAME = ""
            mock_cfg.LITELLM_PREMIUM_MODELS_ALIASES = ["opus"]

            result = _build_premium_budget_error_body(self._BUDGET_EXCEEDED_BODY)

        assert result is None

    def test_returns_none_for_non_json_body(self):
        with patch("codemie.enterprise.litellm.proxy_router.config") as mock_cfg:
            mock_cfg.LITELLM_PREMIUM_MODELS_BUDGET_NAME = "premium_models"
            mock_cfg.LITELLM_PREMIUM_MODELS_ALIASES = ["opus"]

            result = _build_premium_budget_error_body(b"not json at all")

        assert result is None

    def test_returns_none_when_error_type_not_budget_exceeded(self):
        body = b'{"error":{"message":"rate limit hit","type":"rate_limit_error","code":"429"}}'
        with patch("codemie.enterprise.litellm.proxy_router.config") as mock_cfg:
            mock_cfg.LITELLM_PREMIUM_MODELS_BUDGET_NAME = "premium_models"
            mock_cfg.LITELLM_PREMIUM_MODELS_ALIASES = ["opus"]

            result = _build_premium_budget_error_body(body)

        assert result is None

    def test_returns_none_when_end_user_is_regular_not_premium(self):
        # end_user is plain email, not the premium "{email}_{budget_name}" identity
        body = (
            b'{"error":{"message":"ExceededBudget: End User=user@example.com over budget.'
            b' Spend=10.0, Budget=5.0","type":"budget_exceeded","code":"400"}}'
        )
        with patch("codemie.enterprise.litellm.proxy_router.config") as mock_cfg:
            mock_cfg.LITELLM_PREMIUM_MODELS_BUDGET_NAME = "premium_models"
            mock_cfg.LITELLM_PREMIUM_MODELS_ALIASES = ["opus"]

            result = _build_premium_budget_error_body(body)

        assert result is None

    def test_returns_friendly_message_for_premium_budget_exceeded(self):
        with patch(
            "codemie.enterprise.litellm.proxy_router.get_category_budget_id",
            return_value="premium_models",
        ):
            with patch("codemie.enterprise.litellm.proxy_router.config") as mock_cfg:
                mock_cfg.LITELLM_PREMIUM_MODELS_ALIASES = ["opus", "claude-opus-4"]

                result = _build_premium_budget_error_body(self._BUDGET_EXCEEDED_BODY)

        assert result is not None
        data = json.loads(result)
        assert data["error"]["type"] == "budget_exceeded"
        assert data["error"]["code"] == "400"
        msg = data["error"]["message"]
        assert "opus" in msg
        assert "claude-opus-4" in msg
        assert "regular models" in msg
        assert "codemie setup" in msg
        assert "--model" in msg
        assert "https://docs.codemie.ai/user-guide/codemie-cli/" in msg

    def test_friendly_message_lists_all_premium_aliases(self):
        with patch(
            "codemie.enterprise.litellm.proxy_router.get_category_budget_id",
            return_value="premium_models",
        ):
            with patch("codemie.enterprise.litellm.proxy_router.config") as mock_cfg:
                mock_cfg.LITELLM_PREMIUM_MODELS_ALIASES = ["model-a", "model-b", "model-c"]

                result = _build_premium_budget_error_body(self._BUDGET_EXCEEDED_BODY)

        data = json.loads(result)
        msg = data["error"]["message"]
        assert "model-a" in msg
        assert "model-b" in msg
        assert "model-c" in msg

    def test_friendly_message_when_aliases_empty(self):
        with patch(
            "codemie.enterprise.litellm.proxy_router.get_category_budget_id",
            return_value="premium_models",
        ):
            with patch("codemie.enterprise.litellm.proxy_router.config") as mock_cfg:
                mock_cfg.LITELLM_PREMIUM_MODELS_ALIASES = []

                result = _build_premium_budget_error_body(self._BUDGET_EXCEEDED_BODY)

        data = json.loads(result)
        assert "premium models" in data["error"]["message"]

    def test_returns_none_when_error_field_is_not_dict(self):
        body = b'{"error":"something went wrong"}'
        with patch("codemie.enterprise.litellm.proxy_router.config") as mock_cfg:
            mock_cfg.LITELLM_PREMIUM_MODELS_BUDGET_NAME = "premium_models"
            mock_cfg.LITELLM_PREMIUM_MODELS_ALIASES = ["opus"]

            result = _build_premium_budget_error_body(body)

        assert result is None


class TestHandleErrorResponse:
    """Tests for _handle_error_response."""

    @pytest.mark.asyncio
    async def test_passthrough_non_budget_error(self):
        """Non-budget error bodies are forwarded unchanged."""
        original_body = b'{"error":{"message":"rate limit","type":"rate_limit_error","code":"429"}}'
        mock_response = MagicMock()
        mock_response.status_code = 429
        mock_response.headers = httpx.Headers({"content-type": "application/json"})
        mock_response.aread = AsyncMock(return_value=original_body)
        mock_response.aclose = AsyncMock()

        with patch("codemie.enterprise.litellm.proxy_router.is_premium_models_enabled", return_value=True):
            with patch("codemie.enterprise.litellm.proxy_router.config") as mock_cfg:
                mock_cfg.LITELLM_PREMIUM_MODELS_BUDGET_NAME = "premium_models"
                mock_cfg.LITELLM_PREMIUM_MODELS_ALIASES = ["opus"]

                result = await _handle_error_response(mock_response, {})

        assert result.status_code == 429
        assert result.body == original_body

    @pytest.mark.asyncio
    async def test_replaces_premium_budget_exceeded_error(self):
        """Premium budget exceeded error body is replaced with a friendly message."""
        original_body = (
            b'{"error":{"message":"ExceededBudget: End User=user@example.com_premium_models over budget.'
            b' Spend=300.16, Budget=300.0","type":"budget_exceeded","param":null,"code":"400"}}'
        )
        mock_response = MagicMock()
        mock_response.status_code = 400
        mock_response.headers = httpx.Headers({"content-type": "application/json"})
        mock_response.aread = AsyncMock(return_value=original_body)
        mock_response.aclose = AsyncMock()

        with patch("codemie.enterprise.litellm.proxy_router.is_premium_models_enabled", return_value=True):
            with patch(
                "codemie.enterprise.litellm.proxy_router.get_category_budget_id",
                return_value="premium_models",
            ):
                with patch("codemie.enterprise.litellm.proxy_router.config") as mock_cfg:
                    mock_cfg.LITELLM_PREMIUM_MODELS_ALIASES = ["claude-opus-4", "opus"]

                    result = await _handle_error_response(mock_response, {})

        assert result.status_code == 400
        data = json.loads(result.body)
        msg = data["error"]["message"]
        assert "claude-opus-4" in msg
        assert "regular models" in msg
        assert "codemie setup" in msg
        assert "--model" in msg
        assert "https://docs.codemie.ai/user-guide/codemie-cli/" in msg
        # Must not expose the raw LiteLLM internal message
        assert "ExceededBudget" not in msg

    @pytest.mark.asyncio
    async def test_rewritten_error_drops_stale_content_headers(self):
        """Locally rewritten bodies must not reuse upstream Content-Length/Encoding headers."""
        original_body = (
            b'{"error":{"message":"ExceededBudget: End User=user@example.com_premium_models over budget.'
            b' Spend=300.16, Budget=300.0","type":"budget_exceeded","param":null,"code":"400"}}'
        )
        mock_response = MagicMock()
        mock_response.status_code = 400
        mock_response.headers = httpx.Headers({"content-type": "application/json"})
        mock_response.aread = AsyncMock(return_value=original_body)
        mock_response.aclose = AsyncMock()
        response_headers = {
            "content-type": "application/json",
            "content-length": "17",
            "content-encoding": "gzip",
            "x-test-header": "kept",
        }

        with patch("codemie.enterprise.litellm.proxy_router.is_premium_models_enabled", return_value=True):
            with patch("codemie.enterprise.litellm.proxy_router.config") as mock_cfg:
                mock_cfg.LITELLM_PREMIUM_MODELS_BUDGET_NAME = "premium_models"
                mock_cfg.LITELLM_PREMIUM_MODELS_ALIASES = ["claude-opus-4", "opus"]

                result = await _handle_error_response(mock_response, response_headers)

        assert result.headers.get("content-length") != "17"
        assert "content-encoding" not in result.headers
        assert result.headers["x-test-header"] == "kept"

    @pytest.mark.asyncio
    async def test_passthrough_when_premium_disabled(self):
        """When premium feature is disabled, error body is never replaced."""
        original_body = (
            b'{"error":{"message":"ExceededBudget: End User=user@example.com_premium_models over budget.'
            b' Spend=300.16, Budget=300.0","type":"budget_exceeded","param":null,"code":"400"}}'
        )
        mock_response = MagicMock()
        mock_response.status_code = 400
        mock_response.headers = httpx.Headers({"content-type": "application/json"})
        mock_response.aread = AsyncMock(return_value=original_body)
        mock_response.aclose = AsyncMock()

        with patch("codemie.enterprise.litellm.proxy_router.is_premium_models_enabled", return_value=False):
            result = await _handle_error_response(mock_response, {})

        assert result.body == original_body

    @pytest.mark.asyncio
    async def test_passthrough_error_drops_stale_content_headers(self):
        """Even passthrough error bodies are rebuilt locally and need fresh framing headers."""
        original_body = b'{"error":{"message":"rate limit","type":"rate_limit_error","code":"429"}}'
        mock_response = MagicMock()
        mock_response.status_code = 429
        mock_response.headers = httpx.Headers({"content-type": "application/json"})
        mock_response.aread = AsyncMock(return_value=original_body)
        mock_response.aclose = AsyncMock()
        response_headers = {
            "content-type": "application/json",
            "content-length": "7",
            "content-encoding": "gzip",
            "x-test-header": "kept",
        }

        with patch("codemie.enterprise.litellm.proxy_router.is_premium_models_enabled", return_value=False):
            result = await _handle_error_response(mock_response, response_headers)

        assert result.body == original_body
        assert result.headers.get("content-length") != "7"
        assert "content-encoding" not in result.headers
        assert result.headers["x-test-header"] == "kept"

    @pytest.mark.asyncio
    async def test_closes_downstream_on_read_error(self):
        """Downstream response is closed even when body read fails."""
        mock_response = MagicMock()
        mock_response.status_code = 500
        mock_response.headers = httpx.Headers({"content-type": "application/json"})
        mock_response.aread = AsyncMock(side_effect=Exception("read error"))
        mock_response.aclose = AsyncMock()

        with patch("codemie.enterprise.litellm.proxy_router.is_premium_models_enabled", return_value=False):
            result = await _handle_error_response(mock_response, {})

        mock_response.aclose.assert_called_once()
        assert result.status_code == 500


class TestCheckCliVersion:
    def _make_request(self, headers: dict) -> MagicMock:
        """Return a minimal mock Request with the given headers."""
        mock_request = MagicMock()
        mock_request.headers = Headers(headers)
        return mock_request

    def test_check_disabled_when_min_version_empty(self):
        """No exception when CODEMIE_MIN_CLI_VERSION is empty (feature disabled)."""
        request = self._make_request({})
        with patch("codemie.enterprise.litellm.proxy_router.config") as mock_config:
            mock_config.CODEMIE_MIN_CLI_VERSION = ""
            _check_cli_version(request)  # must not raise

    def test_lower_version_is_rejected(self):
        """CLI version below minimum → HTTP 426."""
        request = self._make_request({HEADER_CODEMIE_CLI: "0.9.0"})
        with patch("codemie.enterprise.litellm.proxy_router.config") as mock_config:
            mock_config.CODEMIE_MIN_CLI_VERSION = "1.0.0"
            with pytest.raises(HTTPException) as exc_info:
                _check_cli_version(request)
        assert exc_info.value.status_code == 426
        assert "0.9.0" in exc_info.value.detail
        assert "1.0.0" in exc_info.value.detail

    def test_equal_version_is_allowed(self):
        """CLI version equal to minimum → allowed (no exception)."""
        request = self._make_request({HEADER_CODEMIE_CLI: "1.0.0"})
        with patch("codemie.enterprise.litellm.proxy_router.config") as mock_config:
            mock_config.CODEMIE_MIN_CLI_VERSION = "1.0.0"
            _check_cli_version(request)  # must not raise

    def test_higher_version_is_allowed(self):
        """CLI version above minimum → allowed (no exception)."""
        request = self._make_request({HEADER_CODEMIE_CLI: "2.3.1"})
        with patch("codemie.enterprise.litellm.proxy_router.config") as mock_config:
            mock_config.CODEMIE_MIN_CLI_VERSION = "1.0.0"
            _check_cli_version(request)  # must not raise

    def test_missing_header_is_allowed(self):
        """Missing X-CodeMie-CLI header → non-CLI request, allowed even when min version configured."""
        request = self._make_request({})
        with patch("codemie.enterprise.litellm.proxy_router.config") as mock_config:
            mock_config.CODEMIE_MIN_CLI_VERSION = "1.0.0"
            _check_cli_version(request)  # must not raise — non-CLI client

    def test_invalid_version_format_is_rejected(self):
        """Invalid/unparseable version string → HTTP 426."""
        request = self._make_request({HEADER_CODEMIE_CLI: "not-a-version"})
        with patch("codemie.enterprise.litellm.proxy_router.config") as mock_config:
            mock_config.CODEMIE_MIN_CLI_VERSION = "1.0.0"
            with pytest.raises(HTTPException) as exc_info:
                _check_cli_version(request)
        assert exc_info.value.status_code == 426

    def test_misconfigured_min_version_raises_server_error(self):
        """Invalid CODEMIE_MIN_CLI_VERSION in config → server error (not a 426 aimed at the client)."""
        from packaging.version import InvalidVersion

        request = self._make_request({HEADER_CODEMIE_CLI: "1.0.0"})
        with patch("codemie.enterprise.litellm.proxy_router.config") as mock_config:
            mock_config.CODEMIE_MIN_CLI_VERSION = "not-a-version"
            with pytest.raises(InvalidVersion):
                _check_cli_version(request)

    def test_slash_format_valid_version_is_allowed(self):
        """Header in 'codemie-cli/X.Y.Z' format with sufficient version → allowed."""
        request = self._make_request({HEADER_CODEMIE_CLI: "codemie-cli/1.5.0"})
        with patch("codemie.enterprise.litellm.proxy_router.config") as mock_config:
            mock_config.CODEMIE_MIN_CLI_VERSION = "1.0.0"
            _check_cli_version(request)  # must not raise

    def test_slash_format_low_version_is_rejected(self):
        """Header in 'codemie-cli/X.Y.Z' format with version below minimum → HTTP 426."""
        request = self._make_request({HEADER_CODEMIE_CLI: "codemie-cli/0.5.0"})
        with patch("codemie.enterprise.litellm.proxy_router.config") as mock_config:
            mock_config.CODEMIE_MIN_CLI_VERSION = "1.0.0"
            with pytest.raises(HTTPException) as exc_info:
                _check_cli_version(request)
        assert exc_info.value.status_code == 426

    def test_slash_format_empty_version_is_rejected(self):
        """Header 'codemie-cli/' (slash with empty version part) → HTTP 426, not 500."""
        request = self._make_request({HEADER_CODEMIE_CLI: "codemie-cli/"})
        with patch("codemie.enterprise.litellm.proxy_router.config") as mock_config:
            mock_config.CODEMIE_MIN_CLI_VERSION = "1.0.0"
            with pytest.raises(HTTPException) as exc_info:
                _check_cli_version(request)
        assert exc_info.value.status_code == 426

    @pytest.mark.parametrize("header", ["not-a-version", "0.9.0"])
    def test_rejection_recommends_self_update(self, header):
        """Both 426 paths recommend `codemie self-update`, never npm install."""
        request = self._make_request({HEADER_CODEMIE_CLI: header})
        with patch("codemie.enterprise.litellm.proxy_router.config") as mock_config:
            mock_config.CODEMIE_MIN_CLI_VERSION = "1.0.0"
            with pytest.raises(HTTPException) as exc_info:
                _check_cli_version(request)
        detail = exc_info.value.detail
        assert detail.endswith("Run: codemie self-update")
        assert "npm install" not in detail
        assert header in detail and "1.0.0" in detail


class TestProxyResponseHeaderFiltering:
    """Test response header filtering from LiteLLM."""

    def test_response_headers_filter_litellm_prefix(self):
        """Test that x-litellm-* headers are filtered using the filtering logic."""
        # Simulate downstream response headers
        downstream_headers = httpx.Headers(
            {
                "content-type": "application/json",
                "x-litellm-call-id": "test-call-id",
                "x-litellm-version": "1.83.7",
                "x-litellm-response-cost": "0.0002244",
                "x-litellm-model-id": "claude-4-5-sonnet",
                "x-litellm-key-spend": "602.80",
                "x-custom-header": "should-keep",
                "connection": "keep-alive",  # hop-by-hop header
            }
        )

        # Import the constant from proxy_router
        from codemie.enterprise.litellm.proxy_router import PROXY_RESPONSE_HOP_BY_HOP_HEADERS

        # Apply the same filtering logic as the production code
        response_headers = {
            k: v
            for k, v in downstream_headers.items()
            if k.lower() not in PROXY_RESPONSE_HOP_BY_HOP_HEADERS and not k.lower().startswith("x-litellm-")
        }

        # Verify x-litellm-* headers are filtered
        assert "x-litellm-call-id" not in response_headers
        assert "x-litellm-version" not in response_headers
        assert "x-litellm-response-cost" not in response_headers
        assert "x-litellm-model-id" not in response_headers
        assert "x-litellm-key-spend" not in response_headers

        # Verify hop-by-hop headers are filtered
        assert "connection" not in response_headers

        # Verify other headers pass through
        assert "content-type" in response_headers
        assert response_headers["content-type"] == "application/json"
        assert "x-custom-header" in response_headers
        assert response_headers["x-custom-header"] == "should-keep"

    def test_router_headers_no_longer_pass_through_filter(self):
        """Raw x-litellm-router-* headers are no longer forwarded to clients at all — the
        canonical x-codemie-routing-* vocabulary replaces them entirely (see
        docs/superpowers/specs/2026-09-17-unified-routing-proxy-headers-design.md)."""
        from codemie.enterprise.litellm.proxy_router import (
            _should_forward_response_header,
        )

        downstream_headers = httpx.Headers(
            {
                "content-type": "application/json",
                "x-litellm-router-tier": "COMPLEX",
                "x-litellm-router-cause": "llm_classifier",
                "x-litellm-router-score": "0.75",
                "x-litellm-router-routed-model": "claude-sonnet-5",
                "x-litellm-router-classifier-model": "claude-haiku-4-5-20251001",
                "x-litellm-router-model-name": "claude-only-simple-no-aff",
                "x-litellm-router-type": "complexity",
                "x-litellm-router-signals": '["llm-classifier:COMPLEX"]',
                "x-litellm-model-name": "claude-sonnet-5",
                "x-litellm-response-cost": "0.0002244",
            }
        )

        response_headers = {k: v for k, v in downstream_headers.items() if _should_forward_response_header(k)}

        for header in (
            "x-litellm-router-tier",
            "x-litellm-router-cause",
            "x-litellm-router-score",
            "x-litellm-router-routed-model",
            "x-litellm-router-classifier-model",
            "x-litellm-router-model-name",
            "x-litellm-router-type",
            "x-litellm-router-signals",
        ):
            assert header not in response_headers
        # x-litellm-model-name is NOT a router header — LITELLM_FORWARDED_HEADERS, unaffected.
        assert response_headers["x-litellm-model-name"] == "claude-sonnet-5"
        assert response_headers["content-type"] == "application/json"
        assert "x-litellm-response-cost" not in response_headers

    def test_non_router_litellm_headers_still_stripped(self):
        from codemie.enterprise.litellm.proxy_router import (
            LITELLM_FORWARDED_HEADERS,
            PROXY_RESPONSE_HOP_BY_HOP_HEADERS,
        )

        downstream_headers = httpx.Headers(
            {
                "x-litellm-call-id": "abc123",
                "x-litellm-version": "1.96.2",
                "x-litellm-model-id": "some-id",
                "x-litellm-key-spend": "100.0",
            }
        )

        response_headers = {
            k: v
            for k, v in downstream_headers.items()
            if (
                k.lower() not in PROXY_RESPONSE_HOP_BY_HOP_HEADERS
                and (not k.lower().startswith("x-litellm-") or k.lower() in LITELLM_FORWARDED_HEADERS)
            )
        }

        assert "x-litellm-call-id" not in response_headers
        assert "x-litellm-version" not in response_headers
        assert "x-litellm-model-id" not in response_headers
        assert "x-litellm-key-spend" not in response_headers

    def test_response_headers_carry_canonical_routing_when_only_litellm_decided(self):
        """Even when Switchyard never ran (routing_info is None) and only LiteLLM's own
        auto-router decided, the client must still receive x-codemie-routing-* headers, built by
        parsing LiteLLM's raw response headers — not the raw x-litellm-router-* vocabulary."""
        from codemie.core.proxy_routing_headers import _routing_info_to_headers
        from codemie.enterprise.litellm.proxy_router import _should_forward_response_header
        from codemie.enterprise.litellm.router import routing_info_from_headers

        downstream_headers = httpx.Headers(
            {
                "content-type": "application/json",
                "x-litellm-router-tier": "COMPLEX",
                "x-litellm-router-cause": "llm_classifier",
                "x-litellm-router-routed-model": "claude-sonnet-5",
            }
        )
        response_headers = {k: v for k, v in downstream_headers.items() if _should_forward_response_header(k)}
        client_routing = routing_info_from_headers(downstream_headers)
        response_headers.update(_routing_info_to_headers(client_routing))

        assert response_headers["x-codemie-routing-tier"] == "complex"
        assert response_headers["x-codemie-routing-decision-source"] == "llm-classifier"
        assert response_headers["x-codemie-routed-model"] == "claude-sonnet-5"
        assert response_headers["x-codemie-routing-family"] == "litellm"
        assert "x-litellm-router-tier" not in response_headers

    def test_should_forward_response_header_directly(self):
        """Exercise the actual production predicate (the tests above re-implement its logic
        inline against the raw constants — this one calls _should_forward_response_header
        itself, so a regression in the exposure-policy mechanism is actually caught here)."""
        from codemie.enterprise.litellm.proxy_router import (
            CODEMIE_CACHE_HIT_HEADER,
            _should_forward_response_header,
        )

        # Hop-by-hop and the internal cache-hit marker: always dropped.
        assert _should_forward_response_header("Connection") is False
        assert _should_forward_response_header(CODEMIE_CACHE_HIT_HEADER) is False
        # Non-x-litellm-* headers: always pass.
        assert _should_forward_response_header("content-type") is True
        assert _should_forward_response_header("x-custom-header") is True
        assert _should_forward_response_header("x-codemie-routed-model") is True
        # x-litellm-* internal headers: hidden by default...
        assert _should_forward_response_header("x-litellm-call-id") is False
        assert _should_forward_response_header("x-litellm-key-spend") is False
        # ...router headers are no longer allowlisted — the canonical x-codemie-routing-*
        # vocabulary replaces them entirely (see docs/superpowers/specs/
        # 2026-09-17-unified-routing-proxy-headers-design.md).
        assert _should_forward_response_header("x-litellm-router-tier") is False
        assert _should_forward_response_header("X-LITELLM-ROUTER-TIER") is False  # case-insensitive
        # ...except LITELLM_FORWARDED_HEADERS, which is unaffected.
        assert _should_forward_response_header("x-litellm-model-name") is True

    def test_header_exposure_policy_is_per_prefix_and_allowlist(self):
        """Unit-level coverage of _HeaderExposurePolicy itself, independent of the concrete
        LiteLLM policy — this is the mechanism a second upstream backend would reuse by
        appending its own policy to _HEADER_EXPOSURE_POLICIES."""
        from codemie.enterprise.litellm.proxy_router import _HeaderExposurePolicy

        policy = _HeaderExposurePolicy(prefix="x-newproxy-", exposed=frozenset({"x-newproxy-tier"}))
        assert policy.hides("x-newproxy-internal-id") is True
        assert policy.hides("x-newproxy-tier") is False
        assert policy.hides("x-litellm-router-tier") is False  # different prefix entirely

    def test_switchyard_headers_injected_into_response_headers(self):
        from codemie.core.proxy_routing_headers import _routing_info_to_headers
        from codemie.core.routing_info import RoutingInfo

        routing_info = RoutingInfo(
            routed_model="claude-haiku-4-5-20251001",
            classifier_cost_usd=0.00042,
        )
        response_headers: dict[str, str] = {"content-type": "application/json"}
        response_headers.update(_routing_info_to_headers(routing_info))

        assert response_headers["x-codemie-routed-model"] == "claude-haiku-4-5-20251001"
        assert response_headers["x-codemie-routing-classifier-cost-usd"] == "0.00042"
        assert response_headers["content-type"] == "application/json"  # existing headers preserved


class TestLiteLLMCacheHitUsageTracking:
    """Cache hits are returned but excluded from CodeMie token usage tracking."""

    @pytest.mark.asyncio
    async def test_streaming_cache_hit_does_not_queue_usage_tracking(self):
        from codemie.core.routing_info import RoutingInfo
        from codemie.enterprise.litellm.proxy_router import _streaming_response_with_usage_tracking

        mock_response = MagicMock()
        mock_response.status_code = 200
        mock_response.headers = httpx.Headers({"content-type": "text/event-stream", "x-litellm-cache-hit": "true"})

        async def mock_iter():
            yield b'data: {"choices": [{"delta": {"content": "Cached"}}]}\n\n'
            yield b'data: [DONE]\n\n'

        mock_response.aiter_raw = mock_iter
        mock_response.aclose = AsyncMock()
        mock_background_tasks = MagicMock()
        router_session = MagicMock()
        router_session.routing_info.return_value = RoutingInfo()

        with patch("codemie.enterprise.litellm.proxy_router.logger.debug") as mock_logger_debug:
            with patch("codemie.enterprise.litellm.proxy_router.config") as mock_config:
                mock_config.LLM_PROXY_TRACK_USAGE = True
                with patch("codemie.enterprise.litellm.proxy_router._parse_usage_with_cost") as mock_parse:
                    mock_parse.return_value = {
                        "input_tokens": 10,
                        "output_tokens": 5,
                        "cached_tokens": 0,
                        "cache_creation_tokens": 0,
                        "money_spent": 0.0,
                        "cached_tokens_money_spent": 0.0,
                        "cache_hit": True,
                    }

                    chunks = [
                        chunk
                        async for chunk in _streaming_response_with_usage_tracking(
                            downstream_response=mock_response,
                            user=MagicMock(),
                            endpoint="/v1/chat/completions",
                            request_info={},
                            llm_model="gpt-4",
                            background_tasks=mock_background_tasks,
                            router_session=router_session,
                        )
                    ]

        assert len(chunks) == 2
        mock_parse.assert_called_once()
        mock_background_tasks.add_task.assert_not_called()
        mock_logger_debug.assert_any_call(
            "[USAGE-SKIP-CACHE-HIT] session=None, request=None, model=gpt-4, "
            "input=10, output=5, cached=0, cost=$0.000000"
        )

    @pytest.mark.asyncio
    async def test_streaming_cache_miss_queues_usage_tracking(self):
        from codemie.core.routing_info import RoutingInfo
        from codemie.enterprise.litellm.proxy_router import _streaming_response_with_usage_tracking

        mock_response = MagicMock()
        mock_response.status_code = 200
        mock_response.headers = httpx.Headers({"content-type": "text/event-stream"})

        async def mock_iter():
            yield b'data: {"choices": [{"delta": {"content": "Generated"}}]}\n\n'
            yield b'data: [DONE]\n\n'

        mock_response.aiter_raw = mock_iter
        mock_response.aclose = AsyncMock()
        mock_background_tasks = MagicMock()
        router_session = MagicMock()
        router_session.routing_info.return_value = RoutingInfo()

        with patch("codemie.enterprise.litellm.proxy_router.config") as mock_config:
            mock_config.LLM_PROXY_TRACK_USAGE = True
            with patch("codemie.enterprise.litellm.proxy_router._parse_usage_with_cost") as mock_parse:
                mock_parse.return_value = {
                    "input_tokens": 10,
                    "output_tokens": 5,
                    "cached_tokens": 0,
                    "cache_creation_tokens": 0,
                    "money_spent": 0.1,
                    "cached_tokens_money_spent": 0.0,
                    "cache_hit": False,
                }
                [
                    chunk
                    async for chunk in _streaming_response_with_usage_tracking(
                        downstream_response=mock_response,
                        user=MagicMock(),
                        endpoint="/v1/chat/completions",
                        request_info={},
                        llm_model="gpt-4",
                        background_tasks=mock_background_tasks,
                        router_session=router_session,
                    )
                ]

        mock_background_tasks.add_task.assert_called_once()

    @pytest.mark.asyncio
    async def test_streaming_unsettled_cost_still_queues_usage_tracking(self):
        """An unsettled cost must not lose the token counts nor raise inside the debug logs.

        Both usage debug lines format the cost, and a TypeError there would propagate out of
        the streaming generator and take the request path down.
        """
        from codemie.core.routing_info import RoutingInfo
        from codemie.enterprise.litellm.proxy_router import _streaming_response_with_usage_tracking

        mock_response = MagicMock()
        mock_response.status_code = 200
        mock_response.headers = httpx.Headers({"content-type": "text/event-stream"})

        async def mock_iter():
            yield b'data: {"choices": [{"delta": {"content": "Streamed"}}]}\n\n'
            yield b'data: [DONE]\n\n'

        mock_response.aiter_raw = mock_iter
        mock_response.aclose = AsyncMock()
        mock_background_tasks = MagicMock()
        router_session = MagicMock()
        router_session.routing_info.return_value = RoutingInfo()

        with patch("codemie.enterprise.litellm.proxy_router.logger.debug") as mock_logger_debug:
            with patch("codemie.enterprise.litellm.proxy_router.config") as mock_config:
                mock_config.LLM_PROXY_TRACK_USAGE = True
                with patch("codemie.enterprise.litellm.proxy_router._parse_usage_with_cost") as mock_parse:
                    mock_parse.return_value = {
                        "input_tokens": 10,
                        "output_tokens": 5,
                        "cached_tokens": 0,
                        "cache_creation_tokens": 0,
                        "money_spent": None,
                        "cached_tokens_money_spent": 0.0,
                        "cache_hit": False,
                    }
                    [
                        chunk
                        async for chunk in _streaming_response_with_usage_tracking(
                            downstream_response=mock_response,
                            user=MagicMock(),
                            endpoint="/v1/chat/completions",
                            request_info={},
                            llm_model="claude-sonnet-5",
                            background_tasks=mock_background_tasks,
                            router_session=router_session,
                        )
                    ]

        mock_background_tasks.add_task.assert_called_once()
        assert mock_background_tasks.add_task.call_args.kwargs["money_spent"] is None
        assert mock_background_tasks.add_task.call_args.kwargs["input_tokens"] == 10
        assert mock_background_tasks.add_task.call_args.kwargs["output_tokens"] == 5
        mock_logger_debug.assert_any_call(
            "[USAGE-PARSE-RESULT] session=None, request=None, input=10, output=5, cached=0, cost=unsettled"
        )

    @pytest.mark.asyncio
    async def test_streaming_cache_hit_log_survives_unsettled_cost(self):
        """The cache-hit skip log formats the same cost and must not raise on an absence."""
        from codemie.core.routing_info import RoutingInfo
        from codemie.enterprise.litellm.proxy_router import _streaming_response_with_usage_tracking

        mock_response = MagicMock()
        mock_response.status_code = 200
        mock_response.headers = httpx.Headers({"content-type": "text/event-stream", "x-litellm-cache-hit": "true"})

        async def mock_iter():
            yield b'data: {"choices": [{"delta": {"content": "Cached"}}]}\n\n'
            yield b'data: [DONE]\n\n'

        mock_response.aiter_raw = mock_iter
        mock_response.aclose = AsyncMock()
        mock_background_tasks = MagicMock()
        router_session = MagicMock()
        router_session.routing_info.return_value = RoutingInfo()

        with patch("codemie.enterprise.litellm.proxy_router.logger.debug") as mock_logger_debug:
            with patch("codemie.enterprise.litellm.proxy_router.config") as mock_config:
                mock_config.LLM_PROXY_TRACK_USAGE = True
                with patch("codemie.enterprise.litellm.proxy_router._parse_usage_with_cost") as mock_parse:
                    mock_parse.return_value = {
                        "input_tokens": 10,
                        "output_tokens": 5,
                        "cached_tokens": 0,
                        "cache_creation_tokens": 0,
                        "money_spent": None,
                        "cached_tokens_money_spent": 0.0,
                        "cache_hit": True,
                    }
                    [
                        chunk
                        async for chunk in _streaming_response_with_usage_tracking(
                            downstream_response=mock_response,
                            user=MagicMock(),
                            endpoint="/v1/chat/completions",
                            request_info={},
                            llm_model="claude-sonnet-5",
                            background_tasks=mock_background_tasks,
                            router_session=router_session,
                        )
                    ]

        mock_background_tasks.add_task.assert_not_called()
        mock_logger_debug.assert_any_call(
            "[USAGE-SKIP-CACHE-HIT] session=None, request=None, model=claude-sonnet-5, "
            "input=10, output=5, cached=0, cost=unsettled"
        )


class TestModelsListEndpoint:
    """Tests for /v1/models Switchyard-router augmentation helpers."""

    @pytest.mark.parametrize(
        ("endpoint", "expected"),
        [
            ("/v1/models", True),
            ("v1/models", True),
            ("/v1/models?include=all", True),
            ("/models", True),
            ("/v1/models/gemini-2:generateContent", False),
            ("/v1/messages", False),
            ("/v1/chat/completions", False),
        ],
    )
    def test_is_models_list_endpoint(self, endpoint: str, expected: bool) -> None:
        assert _is_models_list_endpoint(endpoint) is expected

    @staticmethod
    def _router(base_name: str, label: str | None = None) -> SimpleNamespace:
        return SimpleNamespace(base_name=base_name, label=label)

    def test_appends_router_mirroring_openai_shape(self) -> None:
        body = json.dumps(
            {
                "object": "list",
                "data": [{"id": "claude-sonnet-4-6", "object": "model", "created": 1, "owned_by": "codemie"}],
            }
        ).encode()
        router_name = "claude-sonnet-4-6-switchyard-claude-haiku-4-5-20251001-classifier"
        routers = [self._router(router_name, "SY (Classifier)")]
        with patch("codemie.service.llm_service.llm_service.llm_service.get_all_routers", return_value=routers):
            result = json.loads(_augment_models_list_response(body))

        entry = next(e for e in result["data"] if e["id"] == router_name)
        assert entry["object"] == "model"  # mirrored from the template entry

    def test_appends_router_mirroring_anthropic_shape(self) -> None:
        body = json.dumps(
            {
                "data": [{"type": "model", "id": "claude-sonnet-4-6", "display_name": "Claude Sonnet 4.6"}],
                "has_more": False,
            }
        ).encode()
        routers = [self._router("cap-switchyard-eff-classifier", "SY (Classifier)")]
        with patch("codemie.service.llm_service.llm_service.llm_service.get_all_routers", return_value=routers):
            result = json.loads(_augment_models_list_response(body))

        entry = next(e for e in result["data"] if e["id"] == "cap-switchyard-eff-classifier")
        assert entry["type"] == "model"
        assert entry["display_name"] == "SY (Classifier)"

    def test_does_not_duplicate_existing_router(self) -> None:
        body = json.dumps({"object": "list", "data": [{"id": "r-classifier", "object": "model"}]}).encode()
        routers = [self._router("r-classifier", "R")]
        with patch("codemie.service.llm_service.llm_service.llm_service.get_all_routers", return_value=routers):
            result = json.loads(_augment_models_list_response(body))

        assert [e["id"] for e in result["data"]].count("r-classifier") == 1

    def test_empty_data_uses_openai_fallback_shape(self) -> None:
        body = json.dumps({"object": "list", "data": []}).encode()
        routers = [self._router("r-classifier", "R")]
        with patch("codemie.service.llm_service.llm_service.llm_service.get_all_routers", return_value=routers):
            result = json.loads(_augment_models_list_response(body))

        assert result["data"] == [{"id": "r-classifier", "object": "model", "created": 0, "owned_by": "codemie"}]

    def test_no_routers_returns_body_unchanged(self) -> None:
        body = json.dumps({"object": "list", "data": [{"id": "x", "object": "model"}]}).encode()
        with patch("codemie.service.llm_service.llm_service.llm_service.get_all_routers", return_value=[]):
            assert _augment_models_list_response(body) == body

    def test_invalid_body_returned_unchanged(self) -> None:
        assert _augment_models_list_response(b"not json") == b"not json"


class TestFlagPersonalBudgetFallback:
    """EPMCDME-15111 AC6/AC8: default/explicit project without budget is flagged, never silently personal."""

    def _user(self):
        return SimpleNamespace(id="u-1", username="alice", email="alice@example.com")

    def test_flags_named_project_without_scopes(self):
        from codemie.enterprise.litellm.proxy_router import BudgetAvailability, _flag_personal_budget_fallback

        request_info = {"project": "philips-hr"}

        _flag_personal_budget_fallback(self._user(), request_info, BudgetAvailability(user_budget_ids={}))

        assert request_info["budget_fallback_from"] == "philips-hr"
        assert request_info["project"] == "philips-hr"

    @pytest.mark.parametrize("project", ["alice", "alice@example.com", ""])
    def test_personal_identity_is_not_a_fallback(self, project):
        from codemie.enterprise.litellm.proxy_router import BudgetAvailability, _flag_personal_budget_fallback

        request_info = {"project": project}

        _flag_personal_budget_fallback(self._user(), request_info, BudgetAvailability(user_budget_ids={}))

        assert "budget_fallback_from" not in request_info

    @pytest.mark.parametrize("project", ["Alice@Example.com", "ALICE"])
    def test_personal_identity_with_other_casing_is_not_a_fallback(self, project):
        """EPMCDME-16566: the personal project can keep the casing the IdP first delivered."""
        from codemie.enterprise.litellm.proxy_router import BudgetAvailability, _flag_personal_budget_fallback

        request_info = {"project": project}

        _flag_personal_budget_fallback(self._user(), request_info, BudgetAvailability(user_budget_ids={}))

        assert "budget_fallback_from" not in request_info

    def test_funded_project_is_not_flagged(self):
        from codemie.enterprise.litellm.proxy_router import BudgetAvailability, _flag_personal_budget_fallback

        request_info = {"project": "philips-hr"}
        availability = BudgetAvailability(user_budget_ids={}, project_scopes={BudgetCategory.PLATFORM})

        _flag_personal_budget_fallback(self._user(), request_info, availability)

        assert "budget_fallback_from" not in request_info


class TestCliBudgetAttribution:
    """EPMCDME-16625 rows 14-16: CLI requests walk target -> default project -> personal like web traffic."""

    @staticmethod
    def _user(members=("team-a", "team-d"), default="team-d"):
        return SimpleNamespace(
            id="u-1",
            username="alice",
            email="alice@example.com",
            project_names=list(members),
            admin_project_names=[],
            default_project=default,
        )

    @staticmethod
    async def _apply(user, request_info, funded):
        proxy_router = importlib.import_module("codemie.enterprise.litellm.proxy_router")

        funds = AsyncMock(side_effect=lambda _user, _info, project, _budget_ids=None: project in funded)

        with (
            patch.object(proxy_router, "_project_funds_request", new=funds),
            patch.object(proxy_router, "logger") as log,
        ):
            decision = await proxy_router._apply_budget_attribution(user, request_info)
        return decision, log

    @pytest.mark.asyncio
    async def test_cli_header_project_nonmember_is_ignored_and_logged(self):
        request_info = {PROJECT: "foreign", "cli_requested_project": "foreign"}

        decision, log = await self._apply(self._user(members=("team-d",)), request_info, {"foreign", "team-d"})

        assert request_info[PROJECT] == "team-d"
        assert "budget_fallback_from" not in request_info
        assert "cli_requested_project" not in request_info
        assert decision.ignored_cli_project == "foreign"
        assert any("cli_project_header_ignored" in str(call) for call in log.info.call_args_list)

    @pytest.mark.asyncio
    async def test_cli_no_project_charges_funded_default(self):
        request_info = {PROJECT: "team-d"}

        await self._apply(self._user(), request_info, {"team-d"})

        assert request_info[PROJECT] == "team-d"
        assert "budget_fallback_kind" not in request_info

    @pytest.mark.asyncio
    async def test_cli_member_project_unfunded_falls_to_default(self):
        request_info = {PROJECT: "team-a", "cli_requested_project": "team-a"}

        await self._apply(self._user(), request_info, {"team-d"})

        assert request_info[PROJECT] == "team-d"
        assert request_info["budget_fallback_from"] == "team-a"
        assert request_info["budget_fallback_kind"] == "default_project"

    @pytest.mark.asyncio
    async def test_cli_member_project_and_default_unfunded_falls_to_personal(self):
        request_info = {PROJECT: "team-a", "cli_requested_project": "team-a"}

        await self._apply(self._user(), request_info, set())

        # Same personal project name the web path reports, so analytics keep one bucket per user.
        assert request_info[PROJECT] == "alice@example.com"
        assert request_info["budget_fallback_from"] == "team-a"
        assert request_info["budget_fallback_kind"] == "personal"

    @pytest.mark.asyncio
    async def test_cli_user_without_default_and_projects_stays_personal_unflagged(self):
        request_info = {PROJECT: "alice"}

        await self._apply(self._user(members=(), default=None), request_info, set())

        assert request_info[PROJECT] == "alice@example.com"
        assert "budget_fallback_from" not in request_info

    def test_extract_request_info_keeps_the_raw_header_project_for_attribution(self):
        info = _extract_request_info({HEADER_CODEMIE_CLI_PROJECT: "foreign"}, self._user())

        assert info["cli_requested_project"] == "foreign"

    def test_non_member_header_project_never_reaches_credentials_or_analytics(self):
        """CR-005: credential lookup and the personal-key bypass read PROJECT before attribution runs."""
        info = _extract_request_info({HEADER_CODEMIE_CLI_PROJECT: "foreign"}, self._user())

        assert info[PROJECT] == "team-d"

    def test_non_member_header_without_default_uses_the_username(self):
        info = _extract_request_info({HEADER_CODEMIE_CLI_PROJECT: "foreign"}, self._user(members=(), default=None))

        assert info[PROJECT] == "alice"

    def test_member_header_project_is_kept(self):
        info = _extract_request_info({HEADER_CODEMIE_CLI_PROJECT: "team-a"}, self._user())

        assert info[PROJECT] == "team-a"

    def test_case_variant_header_maps_to_the_member_spelling(self):
        """CR-008: a header typed in another case charges the member's own project, as named in the budget."""
        info = _extract_request_info({HEADER_CODEMIE_CLI_PROJECT: "TEAM-A"}, self._user())

        assert info[PROJECT] == "team-a"

    @pytest.mark.asyncio
    async def test_case_variant_header_is_charged_in_the_member_spelling(self):
        request_info = {PROJECT: "team-a", "cli_requested_project": "TEAM-A"}

        await self._apply(self._user(), request_info, {"team-a"})

        assert request_info[PROJECT] == "team-a"
        assert "budget_fallback_from" not in request_info

    @pytest.mark.asyncio
    async def test_funded_check_uses_the_request_category(self):
        """A CLI-only project budget does not fund a platform-category request."""
        proxy_router = importlib.import_module("codemie.enterprise.litellm.proxy_router")

        availability = BudgetAvailability(user_budget_ids={}, project_scopes={BudgetCategory.CLI})
        with (
            patch.object(proxy_router, "_resolve_budget_availability", new=AsyncMock(return_value=availability)),
            patch.object(
                proxy_router,
                "_resolve_tracking_identity",
                return_value=(BudgetCategory.PLATFORM, "alice", None, "gpt-4.1"),
            ),
        ):
            assert await proxy_router._project_funds_request(self._user(), {}, "team-a") is False

    def test_runtime_failure_keeps_the_original_target_and_marks_personal(self):
        from codemie.enterprise.litellm.proxy_router import _flag_personal_budget_fallback

        request_info = {PROJECT: "team-d", "budget_fallback_from": "team-a", "budget_fallback_kind": "default_project"}

        _flag_personal_budget_fallback(
            self._user(), request_info, BudgetAvailability(user_budget_ids={}), project_budget_used=False
        )

        assert request_info["budget_fallback_from"] == "team-a"
        assert request_info["budget_fallback_kind"] == "personal"


def _gateway_user(members=("Proj",)):
    user = MagicMock()
    user.id = "u-gw"
    user.username = "gw-user"
    user.email = "gw-user@example.com"
    user.project_names = list(members)
    user.admin_project_names = []
    user.default_project = None
    user.is_admin_or_maintainer = False
    return user


def test_gateway_request_info_ignores_inbound_headers():
    """Gateway attribution comes from the session and the user only: no header is an input."""
    from codemie.core.constants import CLIENT_TYPE, INTEGRATION, REQUEST_ID, SESSION_ID
    from codemie.enterprise.litellm.proxy_router import _is_cli_request
    from codemie.rest_api.routers.integration_gateway_llm_attribution import gateway_request_info

    info = gateway_request_info(_gateway_user(), "proj")
    other = gateway_request_info(_gateway_user(), "Proj")

    assert info[PROJECT] == "Proj"
    assert info["cli_requested_project"] == "Proj"
    assert info[INTEGRATION] is None
    assert _is_cli_request(info)
    assert info[CLIENT_TYPE] == "codemie-cli"
    assert info[SESSION_ID] and info[REQUEST_ID]
    assert info[SESSION_ID] != other[SESSION_ID] and info[REQUEST_ID] != other[REQUEST_ID]

    not_member = gateway_request_info(_gateway_user(members=("Other",)), "Proj")
    assert not_member[PROJECT] is None
    assert not_member["cli_requested_project"] is None
    assert gateway_request_info(_gateway_user(), None)[PROJECT] is None


def test_gateway_request_info_uses_a_given_request_id_and_mints_one_otherwise():
    from codemie.core.constants import REQUEST_ID, SESSION_ID
    from codemie.rest_api.routers.integration_gateway_llm_attribution import gateway_request_info

    given = gateway_request_info(_gateway_user(), "proj", request_id="fixed-id")
    again = gateway_request_info(_gateway_user(), "proj", request_id="fixed-id")
    minted = gateway_request_info(_gateway_user(), "proj", request_id=None)

    assert given[REQUEST_ID] == again[REQUEST_ID] == "fixed-id"
    assert given[SESSION_ID] != again[SESSION_ID]  # the session id stays per call
    assert minted[REQUEST_ID] and minted[REQUEST_ID] != "fixed-id"


class TestGatewayProxyRoutes:
    """Routes added with a gateway caller dependency take attribution from the caller, not the request."""

    @staticmethod
    def _app(user, project):
        from fastapi import APIRouter, FastAPI

        from codemie.enterprise.litellm.proxy_router import ProxyCaller, add_proxy_routes
        from codemie.rest_api.routers.integration_gateway_llm_attribution import (
            GATEWAY_STRIP_HEADERS,
            GATEWAY_STRIP_PREFIXES,
            gateway_request_info,
        )

        async def gateway_caller() -> ProxyCaller:
            return ProxyCaller(
                user,
                gateway_request_info(user, project),
                strip_headers=GATEWAY_STRIP_HEADERS,
                strip_prefixes=GATEWAY_STRIP_PREFIXES,
            )

        router = APIRouter()
        add_proxy_routes(router, gateway_caller)
        app = FastAPI()
        app.include_router(router, prefix="/gw")
        return app

    def _call(self, inbound_headers, project="Proj"):
        from fastapi.testclient import TestClient

        proxy_router = importlib.import_module("codemie.enterprise.litellm.proxy_router")
        app_key = "-".join(["app", "key", "value"])

        downstream = MagicMock()
        downstream.status_code = 200
        downstream.headers = httpx.Headers({"content-type": "application/json"})

        async def mock_iter():
            yield b'{"choices": []}'

        downstream.aiter_raw = mock_iter

        async def body_stream():
            yield b"{}"

        client = MagicMock()
        client.build_request.return_value = MagicMock()
        client.send = AsyncMock(return_value=downstream)

        with (
            patch.object(proxy_router, "is_litellm_enabled", return_value=True),
            patch.object(proxy_router.config, "LITE_LLM_PROXY_ENDPOINTS", [{"path": "/v1/chat/completions"}]),
            patch.object(proxy_router.config, "LITE_LLM_PROXY_APP_KEY", app_key),
            patch.object(proxy_router.config, "LLM_PROXY_TRACK_USAGE", False),
            patch.object(proxy_router, "resolve_litellm_user_credentials", return_value=None) as resolve,
            patch.object(proxy_router, "_resolve_budget_attribution_stream", new=AsyncMock(return_value=body_stream())),
            patch.object(proxy_router, "_log_proxy_auth_source_selected") as auth_log,
            patch.object(proxy_router, "get_llm_proxy_client", return_value=client),
            patch.object(proxy_router.LLMProxyMonitoringService, "track_proxy_metrics"),
        ):
            app = self._app(_gateway_user(), project)
            response = TestClient(app).post(
                "/gw/v1/chat/completions", json={"model": "gpt-4", "messages": []}, headers=inbound_headers
            )

        assert response.status_code == 200
        sent = {k.lower(): v for k, v in client.build_request.call_args.kwargs["headers"].items()}
        return sent, resolve, auth_log, app_key

    def test_caller_project_and_integration_headers_do_not_change_key(self):
        proxy_router = importlib.import_module("codemie.enterprise.litellm.proxy_router")
        with patch.object(proxy_router, "resolve_integration_credentials") as integration:
            sent, resolve, auth_log, app_key = self._call(
                {HEADER_CODEMIE_CLI_PROJECT: "Elsewhere", HEADER_CODEMIE_INTEGRATION: "integration-x"}, project=None
            )

        assert resolve.call_args.kwargs["project_name"] is None
        integration.assert_not_called()
        assert auth_log.call_args.kwargs["auth_source"] == "app_key"
        assert sent["authorization"] == f"Bearer {app_key}"

    def test_user_route_never_gets_retry_header(self):
        """A default ProxyCaller (the user LLM route) relays a budget 429 with no x-should-retry header."""
        from fastapi.testclient import TestClient

        proxy_router = importlib.import_module("codemie.enterprise.litellm.proxy_router")
        body = b'{"error":{"message":"over budget","type":"budget_exceeded","param":null,"code":"400"}}'
        downstream = httpx.Response(429, content=body, headers={"content-type": "application/json"})

        async def body_stream():
            yield b"{}"

        client = MagicMock()
        client.build_request.return_value = MagicMock()
        client.send = AsyncMock(return_value=downstream)

        with (
            patch.object(proxy_router, "is_litellm_enabled", return_value=True),
            patch.object(proxy_router.config, "LITE_LLM_PROXY_ENDPOINTS", [{"path": "/v1/chat/completions"}]),
            patch.object(proxy_router.config, "LITE_LLM_PROXY_APP_KEY", "-".join(["app", "key", "value"])),
            patch.object(proxy_router.config, "LLM_PROXY_TRACK_USAGE", False),
            patch.object(proxy_router, "resolve_litellm_user_credentials", return_value=None),
            patch.object(proxy_router, "_resolve_budget_attribution_stream", new=AsyncMock(return_value=body_stream())),
            patch.object(proxy_router, "_log_proxy_auth_source_selected"),
            patch.object(proxy_router, "get_llm_proxy_client", return_value=client),
            patch.object(proxy_router.LLMProxyMonitoringService, "track_proxy_metrics"),
        ):
            response = TestClient(self._app(_gateway_user(), "Proj")).post(
                "/gw/v1/chat/completions", json={"model": "gpt-4", "messages": []}
            )

        assert (response.status_code, response.content) == (429, body)
        assert "x-should-retry" not in response.headers

    def test_member_session_project_is_used_for_credentials(self):
        _sent, resolve, _auth_log, _app_key = self._call({HEADER_CODEMIE_CLI_PROJECT: "Elsewhere"}, project="proj")

        assert resolve.call_args.kwargs["project_name"] == "Proj"

    def test_inbound_credential_headers_never_reach_downstream(self):
        secret = "-".join(["caller", "secret"])
        sent, _resolve, _auth_log, app_key = self._call(
            {
                "authorization": f"Bearer {secret}",
                "x-api-key": secret,
                "api-key": secret,
                "x-goog-api-key": secret,
            }
        )

        assert "x-api-key" not in sent
        assert "api-key" not in sent
        assert "x-goog-api-key" not in sent
        assert sent["authorization"] == f"Bearer {app_key}"
        assert secret not in json.dumps(sent)

    def test_inbound_litellm_credential_and_control_headers_never_reach_downstream(self):
        secret = "-".join(["caller", "secret"])
        sent, _resolve, _auth_log, _app_key = self._call(
            {
                "x-litellm-api-key": secret,
                "ocp-apim-subscription-key": secret,
                "x-litellm-tags": "chosen-tag",
                "X-LiteLLM-Timeout": "1",
                "cookie": f"session={secret}",
            }
        )

        assert "x-litellm-api-key" not in sent
        assert "ocp-apim-subscription-key" not in sent
        assert "x-litellm-tags" not in sent
        assert "x-litellm-timeout" not in sent
        assert "cookie" not in sent
        assert secret not in json.dumps(sent)

    def test_gateway_attribution_lives_outside_the_user_proxy_module(self):
        proxy_router = importlib.import_module("codemie.enterprise.litellm.proxy_router")

        for name in ("gateway_request_info", "GATEWAY_STRIP_HEADERS", "GATEWAY_CLIENT_TYPE"):
            assert not hasattr(proxy_router, name)

    def test_user_routes_keep_inbound_api_key_headers(self):
        """The strip set is per caller: user routes forward what they forwarded before."""
        from codemie.enterprise.litellm.proxy_router import _prepare_proxy_headers

        request = MagicMock()
        request.headers = Headers({"x-api-key": "kept"})
        with patch("codemie.enterprise.litellm.proxy_router.config") as mock_config:
            mock_config.LITE_LLM_PROXY_APP_KEY = "app"
            headers = _prepare_proxy_headers(request, request_info={})

        assert headers["x-api-key"] == "kept"


class TestProxyCallerBodyFields:
    """A caller with the default `strip_body_fields` (every user route) forwards the body untouched."""

    def test_user_route_keeps_body_fields(self):
        from fastapi import APIRouter, FastAPI
        from fastapi.testclient import TestClient

        from codemie.enterprise.litellm.proxy_router import ProxyCaller, add_proxy_routes

        proxy_router = importlib.import_module("codemie.enterprise.litellm.proxy_router")
        user = _gateway_user()
        raw = b'{ "model": "gpt-4",  "messages": [], "user": "u1", "tags": ["t"], "metadata": {"k": 1} }'
        seen: list[bytes] = []

        async def capture(body_bytes, user, request_info, user_credentials=None, charges_budget=True):
            seen.append(body_bytes)

            async def stream():
                yield body_bytes

            return stream()

        downstream = MagicMock()
        downstream.status_code = 200
        downstream.headers = httpx.Headers({"content-type": "application/json"})

        async def mock_iter():
            yield b'{"choices": []}'

        downstream.aiter_raw = mock_iter
        client = MagicMock()
        client.build_request.return_value = MagicMock()
        client.send = AsyncMock(return_value=downstream)

        async def caller() -> ProxyCaller:
            return ProxyCaller(user, {})

        router = APIRouter()
        add_proxy_routes(router, caller)
        app = FastAPI()
        app.include_router(router, prefix="/u")

        with (
            patch.object(proxy_router, "is_litellm_enabled", return_value=True),
            patch.object(proxy_router.config, "LITE_LLM_PROXY_ENDPOINTS", [{"path": "/v1/chat/completions"}]),
            patch.object(proxy_router.config, "LLM_PROXY_TRACK_USAGE", False),
            patch.object(proxy_router, "resolve_litellm_user_credentials", return_value=None),
            patch.object(proxy_router, "_resolve_budget_attribution_stream", new=capture),
            patch.object(proxy_router, "get_llm_proxy_client", return_value=client),
            patch.object(proxy_router.LLMProxyMonitoringService, "track_proxy_metrics"),
        ):
            response = TestClient(app).post(
                "/u/v1/chat/completions", content=raw, headers={"content-type": "application/json"}
            )

        assert response.status_code == 200
        assert seen == [raw]


class TestCohortModelAccess:
    """A cohort-limited caller's model is switched to an allowed one, or refused (EPMCDME-19241, AC14)."""

    MA = "codemie.service.llm.model_access"
    MAS = "codemie.service.llm.model_availability_service"
    CTX = "codemie.service.llm.model_access_context"
    PR = "codemie.enterprise.litellm.proxy_router"

    @staticmethod
    def _model(name):
        from codemie.configs.llm_config import LLMModel, ModelStatus

        return LLMModel(base_name=name, deployment_name=f"{name}-dep", enabled=True, status=ModelStatus.ENABLED)

    @staticmethod
    def _router(name, capable, efficient, classifier=None):
        return SimpleNamespace(
            base_name=name,
            label=name,
            enabled=True,
            switchyard=SimpleNamespace(capable_model=capable, efficient_model=efficient, classifier_model=classifier),
        )

    @pytest.fixture
    def projects(self):
        """Project name -> (allowed_models, default_model); a project not listed has no whitelist."""
        return {}

    @pytest.fixture
    def cohort(self, projects):
        """Yields a setter for the cohort list; None means no limit."""
        from unittest.mock import PropertyMock

        from codemie.service.llm_service.llm_service import LLMService, llm_service

        state = {"list": None}
        catalog = [self._model(n) for n in ("haiku", "sonnet", "opus", "gpt")]
        routers = [
            self._router("sy-ok", "sonnet", "haiku"),
            self._router("sy-out", "opus", "haiku"),
            self._router("sy-judged", "sonnet", "haiku", classifier="gpt"),
        ]

        def read(_user_id):
            return state["list"]

        def project(name):
            allowed, default = projects.get(name, (None, None))
            return SimpleNamespace(name=name, id=name, allowed_models=allowed, default_model=default)

        with (
            patch(f"{self.CTX}.customer_config") as ctx_cfg,
            patch(f"{self.MA}.customer_config") as cfg,
            patch(f"{self.MAS}.customer_config") as cfg2,
            patch(f"{self.CTX}.cohort_list_for_user", side_effect=read),
            patch(f"{self.CTX}.BaseMonitoringService.send_count_metric"),
            patch(f"{self.MAS}.Application.get_by_id", side_effect=project),
            patch(f"{self.MA}.has_project_access", return_value=True),
            patch(f"{self.MA}.load_user_override", return_value=None),
            patch(f"{self.MA}.BaseMonitoringService.send_count_metric"),
            patch.object(llm_service, "get_all_llm_model_info", return_value=catalog),
            patch.object(llm_service, "get_llm_routers", return_value=routers),
            patch.object(llm_service, "get_all_routers", return_value=routers),
            patch.object(llm_service, "get_all_embedding_model_info", return_value=[self._model("embed")]),
            patch.object(LLMService, "default_llm_model", new_callable=PropertyMock, return_value="gpt"),
        ):
            ctx_cfg.is_feature_enabled.return_value = True
            cfg.is_feature_enabled.return_value = True
            cfg2.is_feature_enabled.return_value = True

            def set_list(models, defaults=()):
                state["list"] = None if models is None else CohortLimit(frozenset(models), tuple(defaults))

            yield set_list

    @staticmethod
    def _body(model):
        return json.dumps({"model": model, "messages": []}).encode()

    @staticmethod
    def _enforce(*args, **kwargs):
        from codemie.enterprise.litellm.proxy_cohort_access import enforce_cohort_model

        return enforce_cohort_model(*args, **kwargs)

    @staticmethod
    def _user(default_project=None):
        user = MagicMock()
        user.id = "user-1"
        user.username = "u"
        user.email = "u@example.com"
        user.project_names = [default_project] if default_project else []
        user.admin_project_names = []
        user.default_project = default_project
        return user

    @staticmethod
    def _request(body, headers=None):
        request = MagicMock()
        request.method = "POST"
        request.headers = Headers({HEADER_CODEMIE_CLIENT: "cli", **(headers or {})})
        request.body = AsyncMock(return_value=body)
        return request

    def test_disallowed_model_is_rewritten_to_an_allowed_one(self, cohort):
        cohort({"haiku"})
        body_bytes = self._body("opus")
        info = {LLM_MODEL: "opus"}

        new_bytes, new_body = self._enforce(MagicMock(id="user-1"), info, body_bytes, json.loads(body_bytes))

        assert new_body["model"] == "haiku"
        assert json.loads(new_bytes)["model"] == "haiku"
        assert info[LLM_MODEL] == "haiku"

    def test_allowed_model_body_is_untouched(self, cohort):
        cohort({"haiku", "opus"})
        body_bytes = self._body("opus")

        new_bytes, _ = self._enforce(MagicMock(id="user-1"), {LLM_MODEL: "opus"}, body_bytes, json.loads(body_bytes))

        assert new_bytes is body_bytes

    def test_without_a_cohort_limit_nothing_changes(self, cohort):
        cohort(None)
        body_bytes = self._body("opus")

        new_bytes, _ = self._enforce(MagicMock(id="user-1"), {LLM_MODEL: "opus"}, body_bytes, json.loads(body_bytes))

        assert new_bytes is body_bytes

    def test_nothing_allowed_is_refused_403_with_the_no_common_model_message(self, cohort):
        cohort({"not-in-catalog"})
        body_bytes = self._body("opus")

        with pytest.raises(HTTPException) as caught:
            self._enforce(MagicMock(id="user-1"), {LLM_MODEL: "opus"}, body_bytes, json.loads(body_bytes))

        assert (caught.value.status_code, caught.value.detail) == (
            403,
            "None of your cohort's models can be used. Ask an administrator to update your cohort's models.",
        )

    def test_switch_never_lands_on_a_router_the_proxy_cannot_forward(self, cohort, projects):
        """Only the router passes project and cohort here; a fallback to it would forward a virtual model name."""
        cohort({"sy-ok", "sonnet", "haiku"})
        projects["p1"] = (["sy-ok"], None)
        body_bytes = self._body("opus")

        with pytest.raises(HTTPException) as caught:
            self._enforce(MagicMock(id="user-1"), {LLM_MODEL: "opus"}, body_bytes, json.loads(body_bytes), "p1")

        assert caught.value.status_code == 403

    def test_router_the_caller_asked_for_is_kept(self, cohort, projects):
        cohort({"sy-ok", "sonnet", "haiku"})
        projects["p1"] = (["sy-ok"], None)
        body_bytes = self._body("sy-ok")

        new_bytes, _ = self._enforce(
            MagicMock(id="user-1"), {LLM_MODEL: "sy-ok"}, body_bytes, json.loads(body_bytes), "p1"
        )

        assert new_bytes is body_bytes

    def test_project_step_applies_to_the_proxied_model(self, cohort, projects):
        """CR-005: the budget-attributed project's list decides the switch, not only the cohort."""
        projects["Proj"] = (["sonnet-dep"], "sonnet-dep")
        cohort({"haiku", "sonnet"})
        body_bytes = self._body("opus")

        _, new_body = self._enforce(
            MagicMock(id="user-1"), {LLM_MODEL: "opus"}, body_bytes, json.loads(body_bytes), "Proj"
        )

        assert new_body["model"] == "sonnet"

    def test_a_model_on_the_project_list_is_forwarded_unchanged_outside_the_cohort(self, cohort, projects):
        projects["Proj"] = (["opus-dep"], "opus-dep")
        cohort({"haiku"})
        body_bytes = self._body("opus")

        new_bytes, _ = self._enforce(
            MagicMock(id="user-1"), {LLM_MODEL: "opus"}, body_bytes, json.loads(body_bytes), "Proj"
        )

        assert new_bytes is body_bytes

    def test_proxy_access_project_is_the_attributed_project_and_never_the_personal_one(self):
        from codemie.enterprise.litellm.proxy_cohort_access import proxy_access_project

        user = self._user()
        assert proxy_access_project({PROJECT: "Proj"}, user) == "Proj"
        assert proxy_access_project({PROJECT: user.email}, user) is None
        assert proxy_access_project({PROJECT: user.username}, user) is None
        assert proxy_access_project({}, user) is None

    @pytest.mark.asyncio
    async def test_proxy_forwards_the_chosen_model(self, cohort):
        cohort({"haiku"})

        class Stop(Exception):
            pass

        with (
            patch(f"{self.PR}.is_litellm_enabled", return_value=True),
            patch(f"{self.PR}.resolve_litellm_user_credentials", return_value=None),
            patch(f"{self.PR}._resolve_budget_attribution_stream", new=AsyncMock(side_effect=Stop)) as stream,
            pytest.raises(Stop),
        ):
            await _proxy_to_llm_proxy(
                request=self._request(self._body("opus")),
                user=self._user(),
                endpoint="/v1/chat/completions",
                background_tasks=MagicMock(),
            )

        assert json.loads(stream.call_args.kwargs["body_bytes"])["model"] == "haiku"

    @pytest.mark.asyncio
    async def test_proxy_applies_the_default_project_list(self, cohort, projects):
        """CR-005 through the proxy: the caller's default project is the one the request is attributed to."""
        projects["Proj"] = (["sonnet-dep"], "sonnet-dep")
        cohort({"haiku", "sonnet"})

        class Stop(Exception):
            pass

        with (
            patch(f"{self.PR}.is_litellm_enabled", return_value=True),
            patch(f"{self.PR}.resolve_litellm_user_credentials", return_value=None),
            patch(f"{self.PR}._resolve_budget_attribution_stream", new=AsyncMock(side_effect=Stop)) as stream,
            pytest.raises(Stop),
        ):
            await _proxy_to_llm_proxy(
                request=self._request(self._body("opus")),
                user=self._user(default_project="Proj"),
                endpoint="/v1/chat/completions",
                background_tasks=MagicMock(),
            )

        assert json.loads(stream.call_args.kwargs["body_bytes"])["model"] == "sonnet"

    @pytest.mark.asyncio
    async def test_cohort_read_runs_off_the_event_loop(self, cohort):
        """CR-007: the synchronous cohort read never blocks the proxy's event loop."""
        import threading

        cohort({"haiku"})
        loop_thread = threading.current_thread()
        seen = []

        def read(_user_id):
            seen.append(threading.current_thread())
            return CohortLimit(frozenset({"haiku"}))

        class Stop(Exception):
            pass

        with (
            patch(f"{self.CTX}.cohort_list_for_user", side_effect=read),
            patch(f"{self.PR}.is_litellm_enabled", return_value=True),
            patch(f"{self.PR}.resolve_litellm_user_credentials", return_value=None),
            patch(f"{self.PR}._resolve_budget_attribution_stream", new=AsyncMock(side_effect=Stop)),
            pytest.raises(Stop),
        ):
            await _proxy_to_llm_proxy(
                request=self._request(self._body("opus")),
                user=self._user(),
                endpoint="/v1/chat/completions",
                background_tasks=MagicMock(),
            )

        assert seen
        assert all(thread is not loop_thread for thread in seen)

    @pytest.mark.asyncio
    async def test_path_param_model_outside_the_cohort_is_refused(self, cohort):
        """CR-003: a Gemini-style model in the URL path cannot be rewritten, so it is refused."""
        cohort({"haiku"})

        with (
            patch(f"{self.PR}.is_litellm_enabled", return_value=True),
            patch(f"{self.PR}.resolve_litellm_user_credentials", return_value=None),
            patch(f"{self.PR}._resolve_budget_attribution_stream", new=AsyncMock()) as stream,
            pytest.raises(HTTPException) as caught,
        ):
            await _proxy_to_llm_proxy(
                request=self._request(json.dumps({"contents": []}).encode()),
                user=self._user(),
                endpoint="/v1beta/models/opus:generateContent",
                background_tasks=MagicMock(),
                path_params={"model_name": "opus"},
            )

        assert caught.value.status_code == 403
        assert "opus" in caught.value.detail
        stream.assert_not_called()

    @pytest.mark.asyncio
    async def test_path_param_model_is_checked_whatever_the_body_names(self, cohort):
        """The downstream URL keeps the path model, so an allowed model in the JSON body cannot cover for it."""
        cohort({"haiku"})

        with (
            patch(f"{self.PR}.is_litellm_enabled", return_value=True),
            patch(f"{self.PR}.resolve_litellm_user_credentials", return_value=None),
            patch(f"{self.PR}._resolve_budget_attribution_stream", new=AsyncMock()) as stream,
            pytest.raises(HTTPException) as caught,
        ):
            await _proxy_to_llm_proxy(
                request=self._request(json.dumps({"model": "haiku", "contents": []}).encode()),
                user=self._user(),
                endpoint="/v1beta/models/opus:generateContent",
                background_tasks=MagicMock(),
                path_params={"model_name": "opus"},
            )

        assert caught.value.status_code == 403
        assert "opus" in caught.value.detail
        stream.assert_not_called()

    @pytest.mark.asyncio
    async def test_unreadable_cohort_lists_refuse_503_without_dispatching(self, cohort):
        """A failed cohort read leaves model access undecided: the request is refused as retryable, never sent."""
        with (
            patch(f"{self.CTX}.cohort_list_for_user", side_effect=RuntimeError("db down")),
            patch(f"{self.PR}.is_litellm_enabled", return_value=True),
            patch(f"{self.PR}.resolve_litellm_user_credentials", return_value=None),
            patch(f"{self.PR}._resolve_budget_attribution_stream", new=AsyncMock()) as stream,
            pytest.raises(HTTPException) as caught,
        ):
            await _proxy_to_llm_proxy(
                request=self._request(self._body("haiku")),
                user=self._user(),
                endpoint="/v1/chat/completions",
                background_tasks=MagicMock(),
            )

        assert caught.value.status_code == 503
        stream.assert_not_called()

    def test_unreadable_cohort_lists_refuse_the_models_list_503(self, cohort):
        from codemie.enterprise.litellm.proxy_cohort_access import narrow_models_to_cohort

        with (
            patch(f"{self.CTX}.cohort_list_for_user", side_effect=RuntimeError("db down")),
            pytest.raises(HTTPException) as caught,
        ):
            narrow_models_to_cohort([{"id": "haiku"}], [], "user-1")

        assert caught.value.status_code == 503

    def test_disallowed_router_is_switched_to_an_allowed_model(self, cohort):
        cohort({"haiku"})
        body_bytes = self._body("sy-out")

        _, new_body = self._enforce(
            MagicMock(id="user-1"), {LLM_MODEL: "sy-out"}, body_bytes, json.loads(body_bytes), can_route=True
        )

        assert new_body["model"] == "haiku"

    def test_router_whose_classifier_is_outside_the_cohort_is_switched(self, cohort):
        cohort({"sy-judged", "sonnet", "haiku"})
        body_bytes = self._body("sy-judged")

        _, new_body = self._enforce(
            MagicMock(id="user-1"), {LLM_MODEL: "sy-judged"}, body_bytes, json.loads(body_bytes), can_route=True
        )

        assert new_body["model"] == "haiku"

    @pytest.mark.parametrize("models", [{"sy-judged", "sonnet", "haiku", "gpt"}, None])
    def test_router_is_kept_when_its_classifier_is_allowed_or_nothing_limits_the_caller(self, cohort, models):
        cohort(models)
        body_bytes = self._body("sy-judged")

        new_bytes, _ = self._enforce(
            MagicMock(id="user-1"), {LLM_MODEL: "sy-judged"}, body_bytes, json.loads(body_bytes), can_route=True
        )

        assert new_bytes is body_bytes

    def test_refused_router_403_names_the_classifier(self, cohort):
        cohort({"sy-judged", "sy-ok", "sonnet", "haiku"})

        with pytest.raises(HTTPException) as caught:
            self._enforce(MagicMock(id="user-1"), {}, b"{}", {}, path_model="sy-judged")

        assert caught.value.status_code == 403
        assert "it uses gpt (classifier), which your cohort does not allow" in caught.value.detail
        assert "Available models: haiku, sonnet, sy-ok" in caught.value.detail

    @pytest.mark.parametrize(
        ("models", "detail"),
        [
            pytest.param(
                {"sy-ok", "gpt"},
                "Model 'sy-ok' is not allowed by your cohort: it uses sonnet and haiku, which your cohort does not "
                "allow. Available models: gpt",
                id="router-ticked-without-its-models",
            ),
            pytest.param(
                {"sonnet", "haiku"},
                "Model 'sy-ok' is not allowed by your cohort: the router itself is not selected. "
                "Available models: haiku, sonnet",
                id="models-ticked-without-the-router",
            ),
        ],
    )
    def test_router_is_refused_unless_it_and_its_models_are_ticked(self, cohort, models, detail):
        cohort(models)

        with pytest.raises(HTTPException) as caught:
            self._enforce(MagicMock(id="user-1"), {}, b"{}", {}, path_model="sy-ok")

        assert caught.value.status_code == 403
        assert caught.value.detail.endswith(detail)

    def test_disallowed_model_is_switched_to_the_cohort_default(self, cohort):
        cohort({"haiku", "sonnet"}, defaults=["sonnet-dep"])
        body_bytes = self._body("opus")

        _, new_body = self._enforce(MagicMock(id="user-1"), {LLM_MODEL: "opus"}, body_bytes, json.loads(body_bytes))

        assert new_body["model"] == "sonnet"

    @pytest.fixture
    def auto_router(self, cohort):
        """Adds 'auto', a LiteLLM auto-router calling haiku and sonnet with gpt as its classifier."""
        from codemie.configs.llm_config import LiteLLMRouterConfig, RouterTier, RouterTiers
        from codemie.service.llm_service.llm_service import llm_service

        low, high = RouterTier(model="haiku"), RouterTier(model="sonnet")
        tiers = RouterTiers(simple=low, medium=low, complex=high, reasoning=high)
        auto = self._model("auto").model_copy(
            update={"litellm_router": LiteLLMRouterConfig(tiers=tiers, classifier_model="gpt")}
        )
        catalog = [*llm_service.get_all_llm_model_info(), auto]
        with patch.object(llm_service, "get_all_llm_model_info", return_value=catalog):
            yield cohort

    @pytest.mark.parametrize(
        ("models", "chosen"),
        [
            pytest.param({"auto", "haiku", "sonnet", "gpt"}, "auto", id="router-and-every-model-allowed"),
            pytest.param({"haiku", "sonnet", "gpt"}, "gpt", id="models-ticked-without-the-router"),
            pytest.param({"auto", "haiku", "sonnet"}, "haiku", id="classifier-missing"),
            pytest.param({"auto", "haiku", "gpt"}, "gpt", id="tier-missing"),
        ],
    )
    def test_auto_router_is_kept_only_when_it_and_every_model_it_calls_are_allowed(self, auto_router, models, chosen):
        auto_router(models)
        body_bytes = self._body("auto")

        _, new_body = self._enforce(MagicMock(id="user-1"), {LLM_MODEL: "auto"}, body_bytes, json.loads(body_bytes))

        assert new_body["model"] == chosen

    @pytest.mark.parametrize(
        ("models", "listed"),
        [
            pytest.param(
                {"auto", "sy-ok", "sy-judged", "haiku", "sonnet", "gpt"},
                ["haiku", "sonnet", "gpt", "auto", "sy-ok", "sy-judged"],
                id="every-model-allowed",
            ),
            pytest.param({"haiku", "sonnet", "gpt"}, ["haiku", "sonnet", "gpt"], id="routers-not-ticked"),
            pytest.param({"auto", "sy-ok", "haiku", "sonnet"}, ["haiku", "sonnet", "sy-ok"], id="classifier-missing"),
        ],
    )
    def test_models_list_offers_an_auto_router_only_when_it_and_every_model_it_calls_are_allowed(
        self, auto_router, models, listed
    ):
        auto_router(models)
        body = json.dumps({"object": "list", "data": [{"id": i} for i in ("haiku", "sonnet", "gpt", "auto")]})

        result = json.loads(_augment_models_list_response(body.encode(), "user-1"))

        assert [e["id"] for e in result["data"]] == listed

    def test_switch_lands_on_an_allowed_router_where_the_endpoint_can_route_it(self, cohort, projects):
        cohort({"sy-ok", "sonnet", "haiku"})
        projects["p1"] = (["sy-ok"], None)
        body_bytes = self._body("opus")

        _, new_body = self._enforce(
            MagicMock(id="user-1"), {LLM_MODEL: "opus"}, body_bytes, json.loads(body_bytes), "p1", can_route=True
        )

        assert new_body["model"] == "sy-ok"

    @pytest.mark.asyncio
    async def test_refused_router_never_reaches_its_classifier(self, cohort):
        cohort({"not-in-catalog"})

        with (
            patch("codemie.core.router_proxy_session.RouterProxySession.decide_and_rewrite", new=AsyncMock()) as decide,
            pytest.raises(HTTPException) as caught,
        ):
            await _proxy_to_llm_proxy(
                request=self._request(self._body("sy-ok")),
                user=self._user(),
                endpoint="/v1/chat/completions",
                background_tasks=MagicMock(),
            )

        assert caught.value.status_code == 403
        decide.assert_not_called()

    @pytest.mark.parametrize(
        "extra",
        [
            {"fallbacks": ["opus"]},
            {"context_window_fallbacks": [{"haiku": ["opus"]}]},
            {"content_policy_fallbacks": [{"haiku": ["opus"]}]},
            {"router_settings_override": {"fallbacks": [{"haiku": ["opus"]}]}},
        ],
    )
    def test_fallback_models_are_dropped_for_a_limited_caller(self, cohort, extra):
        cohort({"haiku"})
        body = {"model": "haiku", "messages": [], **extra}

        new_bytes, _ = self._enforce(MagicMock(id="user-1"), {LLM_MODEL: "haiku"}, json.dumps(body).encode(), body)

        assert b"opus" not in new_bytes
        assert json.loads(new_bytes)["model"] == "haiku"

    def test_fallback_models_are_kept_without_a_cohort_limit(self, cohort):
        cohort(None)
        body = {"model": "haiku", "fallbacks": ["opus"]}
        body_bytes = json.dumps(body).encode()

        new_bytes, _ = self._enforce(MagicMock(id="user-1"), {LLM_MODEL: "haiku"}, body_bytes, body)

        assert new_bytes is body_bytes

    def test_models_list_keeps_embedding_models(self, cohort):
        from codemie.enterprise.litellm.proxy_cohort_access import narrow_models_to_cohort

        cohort({"haiku"})
        data = [{"id": "haiku"}, {"id": "opus"}, {"id": "embed"}, {"id": "embed-dep"}]

        kept, _ = narrow_models_to_cohort(data, [], "user-1")

        assert [entry["id"] for entry in kept] == ["haiku", "embed", "embed-dep"]

    def test_gateway_call_without_a_project_uses_the_default_project(self):
        from codemie.enterprise.litellm.proxy_cohort_access import proxy_access_project

        assert proxy_access_project({PROJECT: None}, self._user(default_project="Proj")) == "Proj"

    @staticmethod
    def _multipart(model):
        fields = [("file", "a.wav", "audio-bytes")] + ([("model", None, model)] if model else [])
        parts = []
        for name, filename, value in fields:
            disposition = f'form-data; name="{name}"' + (f'; filename="{filename}"' if filename else "")
            parts.append(f"--XB\r\nContent-Disposition: {disposition}\r\n\r\n{value}\r\n")
        return ("".join(parts) + "--XB--\r\n").encode(), "multipart/form-data; boundary=XB"

    @pytest.mark.parametrize(
        "content_type,body,expected",
        [
            ("application/x-www-form-urlencoded", b"model=opus&prompt=hi", "opus"),
            ("application/x-www-form-urlencoded", b"prompt=hi", None),
            ("application/x-www-form-urlencoded", b"model=haiku&model=opus", None),
            ("application/x-www-form-urlencoded", b"model=&model=opus", None),
        ],
    )
    def test_form_model_reads_urlencoded_bodies(self, content_type, body, expected):
        from codemie.enterprise.litellm.proxy_cohort_access import form_model

        assert form_model(content_type, body) == expected

    def test_form_model_reads_multipart_bodies(self):
        from codemie.enterprise.litellm.proxy_cohort_access import form_model

        body, content_type = self._multipart("opus")
        assert form_model(content_type, body) == "opus"
        body, content_type = self._multipart(None)
        assert form_model(content_type, body) is None
        first, content_type = self._multipart("haiku")
        second, _ = self._multipart("opus")
        assert form_model(content_type, first.replace(b"--XB--\r\n", b"") + second) is None

    async def _proxy_form(self, body, content_type, default_project=None):
        with (
            patch(f"{self.PR}.is_litellm_enabled", return_value=True),
            patch(f"{self.PR}.resolve_litellm_user_credentials", return_value=None),
            patch(f"{self.PR}._resolve_budget_attribution_stream", new=AsyncMock()) as stream,
            pytest.raises(HTTPException) as caught,
        ):
            await _proxy_to_llm_proxy(
                request=self._request(body, headers={"content-type": content_type}),
                user=self._user(default_project),
                endpoint="/v1/audio/transcriptions",
                background_tasks=MagicMock(),
            )
        stream.assert_not_called()
        return caught.value

    @pytest.mark.asyncio
    async def test_form_request_model_outside_the_cohort_is_refused(self, cohort):
        cohort({"haiku"})
        body, content_type = self._multipart("opus")

        refusal = await self._proxy_form(body, content_type)

        assert refusal.status_code == 403
        assert "opus" in refusal.detail

    @pytest.mark.asyncio
    async def test_form_request_whose_model_cannot_be_read_is_refused_for_a_limited_caller(self, cohort):
        from codemie.enterprise.litellm.proxy_cohort_access import FORM_MODEL_UNREADABLE

        cohort({"haiku"})
        body, content_type = self._multipart(None)

        refusal = await self._proxy_form(body, content_type)

        assert refusal.status_code == 403
        assert refusal.detail == FORM_MODEL_UNREADABLE

    async def _proxy_chat(self, body: bytes, headers: dict, default_project: str | None = None):
        class Stop(Exception):
            pass

        with (
            patch(f"{self.PR}.is_litellm_enabled", return_value=True),
            patch(f"{self.PR}.resolve_litellm_user_credentials", return_value=None),
            patch(f"{self.PR}._resolve_budget_attribution_stream", new=AsyncMock(side_effect=Stop)),
            pytest.raises((HTTPException, Stop)) as caught,
        ):
            await _proxy_to_llm_proxy(
                request=self._request(body, headers={"content-type": "application/json", **headers}),
                user=self._user(default_project),
                endpoint="/v1/chat/completions",
                background_tasks=MagicMock(),
            )
        return caught.value

    @staticmethod
    def _chat_body(model: str) -> bytes:
        return json.dumps({"model": model, "messages": [{"role": "user", "content": "hi"}]}).encode()

    @pytest.mark.parametrize(
        ("body", "headers"),
        [
            pytest.param(gzip.compress(b'{"model": "opus", "messages": []}'), {"content-encoding": "gzip"}, id="gzip"),
            pytest.param(b'{"model": "opus", "messages": []}', {"content-encoding": "zstd"}, id="encoded-json"),
            pytest.param(b"\x1f\x8b not json", {}, id="unreadable"),
        ],
    )
    @pytest.mark.asyncio
    async def test_body_the_proxy_cannot_read_is_refused_for_a_limited_caller(self, cohort, body, headers):
        from codemie.enterprise.litellm.proxy_cohort_access import BODY_UNREADABLE

        cohort({"haiku"})

        refusal = await self._proxy_chat(body, headers)

        assert isinstance(refusal, HTTPException)
        assert (refusal.status_code, refusal.detail) == (403, BODY_UNREADABLE)

    @pytest.mark.asyncio
    async def test_compressed_body_passes_unchanged_without_a_cohort_limit(self, cohort):
        cohort(None)

        outcome = await self._proxy_chat(gzip.compress(self._chat_body("opus")), {"content-encoding": "gzip"})

        assert not isinstance(outcome, HTTPException)

    @pytest.mark.asyncio
    async def test_identity_encoded_json_body_is_checked_as_usual(self, cohort):
        cohort({"haiku"})

        outcome = await self._proxy_chat(self._chat_body("haiku"), {"content-encoding": "identity"})

        assert not isinstance(outcome, HTTPException)

    @pytest.mark.asyncio
    async def test_form_request_model_inside_the_cohort_passes(self, cohort):
        cohort({"haiku"})
        body, content_type = self._multipart("haiku")

        class Stop(Exception):
            pass

        with (
            patch(f"{self.PR}.is_litellm_enabled", return_value=True),
            patch(f"{self.PR}.resolve_litellm_user_credentials", return_value=None),
            patch(f"{self.PR}._resolve_budget_attribution_stream", new=AsyncMock(side_effect=Stop)),
            pytest.raises(Stop),
        ):
            await _proxy_to_llm_proxy(
                request=self._request(body, headers={"content-type": content_type}),
                user=self._user(),
                endpoint="/v1/audio/transcriptions",
                background_tasks=MagicMock(),
            )

    @pytest.mark.asyncio
    async def test_path_param_model_inside_the_cohort_passes(self, cohort):
        cohort({"haiku"})

        class Stop(Exception):
            pass

        with (
            patch(f"{self.PR}.is_litellm_enabled", return_value=True),
            patch(f"{self.PR}.resolve_litellm_user_credentials", return_value=None),
            patch(f"{self.PR}._resolve_budget_attribution_stream", new=AsyncMock(side_effect=Stop)),
            pytest.raises(Stop),
        ):
            await _proxy_to_llm_proxy(
                request=self._request(json.dumps({"contents": []}).encode()),
                user=self._user(),
                endpoint="/v1beta/models/haiku:generateContent",
                background_tasks=MagicMock(),
                path_params={"model_name": "haiku"},
            )

    @pytest.mark.asyncio
    async def test_header_model_on_a_non_json_body_outside_the_cohort_is_refused(self, cohort):
        """CR-003: a multipart body's model is taken from the CLI model header and checked, never skipped."""
        cohort({"haiku"})

        with (
            patch(f"{self.PR}.is_litellm_enabled", return_value=True),
            patch(f"{self.PR}.resolve_litellm_user_credentials", return_value=None),
            patch(f"{self.PR}._resolve_budget_attribution_stream", new=AsyncMock()) as stream,
            pytest.raises(HTTPException) as caught,
        ):
            await _proxy_to_llm_proxy(
                request=self._request(b"--boundary\r\nmultipart", {HEADER_CODEMIE_CLI_MODEL: "opus"}),
                user=self._user(),
                endpoint="/v1/audio/transcriptions",
                background_tasks=MagicMock(),
            )

        assert caught.value.status_code == 403
        stream.assert_not_called()

    @pytest.mark.asyncio
    async def test_embeddings_request_is_not_limited(self, cohort):
        """CR-004: embedding models are a non-goal, so an embeddings call keeps its model."""
        cohort({"haiku"})

        class Stop(Exception):
            pass

        body = json.dumps({"model": "text-embedding-3", "input": "x"}).encode()
        with (
            patch(f"{self.PR}.is_litellm_enabled", return_value=True),
            patch(f"{self.PR}.resolve_litellm_user_credentials", return_value=None),
            patch(f"{self.PR}._resolve_budget_attribution_stream", new=AsyncMock(side_effect=Stop)) as stream,
            pytest.raises(Stop),
        ):
            await _proxy_to_llm_proxy(
                request=self._request(body),
                user=self._user(),
                endpoint="/v1/embeddings",
                background_tasks=MagicMock(),
            )

        assert json.loads(stream.call_args.kwargs["body_bytes"])["model"] == "text-embedding-3"

    @pytest.mark.asyncio
    async def test_proxy_refuses_when_nothing_is_allowed(self, cohort):
        cohort({"not-in-catalog"})

        with (
            patch(f"{self.PR}.is_litellm_enabled", return_value=True),
            patch(f"{self.PR}.resolve_litellm_user_credentials", return_value=None),
            patch(f"{self.PR}._resolve_budget_attribution_stream", new=AsyncMock()) as stream,
            pytest.raises(HTTPException) as caught,
        ):
            await _proxy_to_llm_proxy(
                request=self._request(self._body("opus")),
                user=self._user(),
                endpoint="/v1/chat/completions",
                background_tasks=MagicMock(),
            )

        assert caught.value.status_code == 403
        stream.assert_not_called()

    def test_gateway_route_refuses_when_nothing_is_allowed(self, cohort):
        from fastapi.testclient import TestClient

        cohort({"not-in-catalog"})
        with (
            patch(f"{self.PR}.is_litellm_enabled", return_value=True),
            patch(f"{self.PR}.config.LITE_LLM_PROXY_ENDPOINTS", [{"path": "/v1/chat/completions"}]),
            patch(f"{self.PR}.resolve_litellm_user_credentials", return_value=None),
            patch(f"{self.PR}._resolve_budget_attribution_stream", new=AsyncMock()),
        ):
            app = TestGatewayProxyRoutes._app(_gateway_user(), "Proj")
            response = TestClient(app).post("/gw/v1/chat/completions", json={"model": "opus", "messages": []})

        assert response.status_code == 403
        assert "None of your cohort's models can be used" in response.text

    @staticmethod
    def _models_body():
        ids = ("haiku", "sonnet", "opus", "gpt")
        return json.dumps({"object": "list", "data": [{"id": i, "object": "model"} for i in ids]}).encode()

    def test_models_list_keeps_only_allowed_models_and_routers(self, cohort):
        cohort({"sy-ok", "haiku", "sonnet"})

        result = json.loads(_augment_models_list_response(self._models_body(), "user-1"))

        assert [e["id"] for e in result["data"]] == ["haiku", "sonnet", "sy-ok"]

    def test_models_list_applies_the_project_step(self, cohort, projects):
        """CR-006: the list is what a request in the attributed project would be allowed."""
        projects["Proj"] = (["haiku-dep", "opus-dep"], "haiku-dep")
        cohort({"haiku", "sonnet"})

        result = json.loads(_augment_models_list_response(self._models_body(), "user-1", "Proj"))

        assert [e["id"] for e in result["data"]] == ["haiku", "opus"]

    def test_models_list_unchanged_in_content_without_a_limit(self, cohort):
        cohort(None)

        result = json.loads(_augment_models_list_response(self._models_body(), "user-1"))

        assert [e["id"] for e in result["data"]] == ["haiku", "sonnet", "opus", "gpt", "sy-ok", "sy-out", "sy-judged"]

    @pytest.mark.asyncio
    async def test_models_list_response_is_narrowed_for_the_caller(self, cohort):
        """CR-014: GET /v1/models through the response builder narrows by the calling user, off the loop."""
        import threading

        from codemie.enterprise.litellm.proxy_router import _build_proxy_response

        cohort({"haiku", "sonnet"})
        loop_thread = threading.current_thread()
        seen = []

        def read(_user_id):
            seen.append((_user_id, threading.current_thread()))
            return CohortLimit(frozenset({"sy-ok", "haiku", "sonnet"}))

        downstream = MagicMock()
        downstream.aread = AsyncMock(return_value=self._models_body())
        downstream.aclose = AsyncMock()
        downstream.headers = {"content-type": "application/json"}
        with patch(f"{self.CTX}.cohort_list_for_user", side_effect=read):
            response = await _build_proxy_response(
                downstream_response=downstream,
                response_headers={},
                response_status=200,
                endpoint="/v1/models",
                user=self._user(),
                request_info={},
                llm_model="unknown",
                background_tasks=MagicMock(),
                router_session=MagicMock(),
                session_id=None,
                request_id=None,
            )

        assert [e["id"] for e in json.loads(response.body)["data"]] == ["haiku", "sonnet", "sy-ok"]
        assert [user_id for user_id, _ in seen] == ["user-1"]
        assert all(thread is not loop_thread for _, thread in seen)

    def _enforce_body(self, body: dict, project: str = "Proj", **kwargs):
        body_bytes = json.dumps(body).encode()
        user = MagicMock(id="user-1")
        return body_bytes, *self._enforce(user, {LLM_MODEL: body["model"]}, body_bytes, body, project, **kwargs)

    @pytest.fixture
    def unreadable_cohort(self, cohort):
        with patch(f"{self.CTX}.cohort_list_for_user", side_effect=RuntimeError("db down")):
            yield

    #: How a request names a model the proxy cannot rewrite, as enforce_cohort_model receives it.
    NOT_REWRITABLE = [
        pytest.param({}, b"{}", {}, {"path_model": "opus"}, id="path"),
        pytest.param({}, b"model=opus", None, {"form_content_type": "application/x-www-form-urlencoded"}, id="form"),
        pytest.param({LLM_MODEL: "opus"}, b"{}", {}, {}, id="header"),
    ]

    def test_model_off_the_project_list_is_switched_although_the_cohort_allows_it(self, cohort, projects):
        projects["Proj"] = (["sonnet-dep"], "sonnet-dep")
        cohort({"opus", "haiku"})

        _, new_bytes, _ = self._enforce_body({"model": "opus"})

        assert json.loads(new_bytes)["model"] == "sonnet"

    @pytest.mark.parametrize(("info", "body_bytes", "body", "kwargs"), NOT_REWRITABLE)
    def test_model_off_the_project_list_is_refused_where_it_cannot_be_rewritten(
        self, cohort, projects, info, body_bytes, body, kwargs
    ):
        projects["Proj"] = (["sonnet-dep"], "sonnet-dep")
        cohort({"opus", "haiku"})

        with pytest.raises(HTTPException) as caught:
            self._enforce(MagicMock(id="user-1"), dict(info), body_bytes, body, "Proj", **kwargs)

        assert caught.value.status_code == 403
        assert caught.value.detail.endswith("Model 'opus' is not allowed. Available models: sonnet")

    @pytest.mark.parametrize(("requested", "forwarded"), [("opus", "opus"), ("sonnet", "opus"), ("haiku", "opus")])
    def test_personal_override_decides_over_the_project_list_and_the_cohort(
        self, cohort, projects, requested, forwarded
    ):
        projects["Proj"] = (["sonnet-dep"], "sonnet-dep")
        cohort({"haiku"})
        override = SimpleNamespace(allowed_models=["opus-dep"], default_model="opus-dep")

        with patch(f"{self.MA}.load_user_override", return_value=override):
            _, new_bytes, _ = self._enforce_body({"model": requested})

        assert json.loads(new_bytes)["model"] == forwarded

    def test_listed_router_is_kept_although_the_cohort_has_neither_it_nor_its_models(self, cohort, projects):
        projects["Proj"] = (["sy-out"], None)
        cohort({"haiku"})

        body_bytes, new_bytes, _ = self._enforce_body({"model": "sy-out"}, can_route=True)

        assert new_bytes is body_bytes

    @pytest.mark.parametrize(
        ("body", "headers"),
        [
            pytest.param(gzip.compress(b'{"model": "opus"}'), {"content-encoding": "gzip"}, id="gzip"),
            pytest.param(b"\x1f\x8b not json", {}, id="unreadable"),
        ],
    )
    @pytest.mark.asyncio
    async def test_unreadable_body_is_refused_although_the_project_list_decides(self, cohort, projects, body, headers):
        from codemie.enterprise.litellm.proxy_cohort_access import BODY_UNREADABLE

        projects["Proj"] = (["opus-dep"], "opus-dep")
        cohort({"haiku"})

        refusal = await self._proxy_chat(body, headers, default_project="Proj")

        assert (refusal.status_code, refusal.detail) == (403, BODY_UNREADABLE)

    def test_fallback_models_are_dropped_although_the_project_list_decides(self, cohort, projects):
        projects["Proj"] = (["opus-dep"], "opus-dep")
        cohort({"haiku"})

        _, new_bytes, _ = self._enforce_body({"model": "opus", "fallbacks": ["gpt"]})

        assert json.loads(new_bytes) == {"model": "opus"}

    def test_project_list_is_not_applied_without_a_cohort_limit(self, cohort, projects):
        projects["Proj"] = (["sonnet-dep"], "sonnet-dep")
        cohort(None)

        body_bytes, new_bytes, _ = self._enforce_body({"model": "opus", "fallbacks": ["gpt"]})

        assert new_bytes is body_bytes

    @pytest.mark.usefixtures("unreadable_cohort")
    def test_listed_model_is_forwarded_without_fallbacks_when_the_cohort_cannot_be_read(self, projects):
        projects["Proj"] = (["opus-dep"], "opus-dep")

        _, new_bytes, _ = self._enforce_body({"model": "opus", "fallbacks": ["gpt"]})

        assert json.loads(new_bytes) == {"model": "opus"}

    @pytest.mark.usefixtures("unreadable_cohort")
    def test_model_in_the_override_is_forwarded_when_the_cohort_cannot_be_read(self):
        override = SimpleNamespace(allowed_models=["opus-dep"], default_model="opus-dep")

        with patch(f"{self.MA}.load_user_override", return_value=override):
            body_bytes, new_bytes, _ = self._enforce_body({"model": "opus"})

        assert new_bytes is body_bytes

    @pytest.mark.usefixtures("unreadable_cohort")
    @pytest.mark.parametrize(
        ("info", "body_bytes", "body", "kwargs"),
        [
            *NOT_REWRITABLE,
            pytest.param({LLM_MODEL: "opus"}, b'{"model": "opus"}', {"model": "opus"}, {}, id="json-body"),
        ],
    )
    def test_unlisted_model_is_503_when_the_cohort_cannot_be_read(self, projects, info, body_bytes, body, kwargs):
        projects["Proj"] = (["sonnet-dep"], "sonnet-dep")

        with pytest.raises(HTTPException) as caught:
            self._enforce(MagicMock(id="user-1"), dict(info), body_bytes, body, "Proj", **kwargs)

        assert caught.value.status_code == 503

    @pytest.mark.usefixtures("unreadable_cohort")
    @pytest.mark.asyncio
    async def test_unreadable_body_is_503_when_the_cohort_cannot_be_read(self, projects):
        projects["Proj"] = (["opus-dep"], "opus-dep")

        refusal = await self._proxy_chat(b"\x1f\x8b not json", {}, default_project="Proj")

        assert refusal.status_code == 503

    @pytest.mark.usefixtures("unreadable_cohort")
    @pytest.mark.asyncio
    async def test_unreadable_form_is_503_when_the_cohort_cannot_be_read(self, projects):
        projects["Proj"] = (["opus-dep"], "opus-dep")
        body, content_type = self._multipart(None)

        refusal = await self._proxy_form(body, content_type, default_project="Proj")

        assert refusal.status_code == 503

    UNREADABLE_LISTS = pytest.mark.parametrize(
        "read",
        [
            pytest.param("codemie.service.llm.model_access.has_project_access", id="access"),
            pytest.param("codemie.service.llm.model_access.load_user_override", id="override"),
            pytest.param("codemie.service.llm.model_availability_service.Application.get_by_id", id="project-list"),
        ],
    )

    @UNREADABLE_LISTS
    @pytest.mark.usefixtures("unreadable_cohort")
    def test_call_is_503_when_neither_the_cohort_nor_the_lists_can_be_read(self, read):
        with patch(read, side_effect=RuntimeError("db down")), pytest.raises(HTTPException) as caught:
            self._enforce_body({"model": "opus"})

        assert caught.value.status_code == 503

    @UNREADABLE_LISTS
    def test_models_list_is_503_when_the_lists_cannot_be_read(self, cohort, read):
        cohort({"opus"})

        with patch(read, side_effect=RuntimeError("db down")), pytest.raises(HTTPException) as caught:
            _augment_models_list_response(self._models_body(), "user-1", "Proj")

        assert caught.value.status_code == 503

    async def _list_models(self, funding: _Funding) -> tuple[list[str], dict]:
        """GET /v1/models naming team-a, by a member of team-a and team-d (the default project).

        Returns the listed ids and the request_info the metrics received."""
        from contextlib import ExitStack

        from fastapi import BackgroundTasks

        from codemie.configs import config
        from codemie.rest_api.security.user import User

        with patch.object(config, "ENV", "dev"):
            user = User(
                id="user-1",
                username="alice",
                email="alice@example.com",
                project_names=["team-a", "team-d", "alice@example.com"],
                default_project="team-d",
            )
        request = self._request(b"", {HEADER_CODEMIE_CLIENT: "codemie-cli", HEADER_CODEMIE_CLI_PROJECT: "team-a"})
        request.method = "GET"
        client = MagicMock()
        client.send = AsyncMock(return_value=httpx.Response(200, content=self._models_body()))
        background_tasks = BackgroundTasks()
        repositories = "codemie.repository"
        with ExitStack() as stack:
            for context in (
                patch(f"{self.PR}.is_litellm_enabled", return_value=True),
                patch(f"{self.PR}.config.LITE_LLM_PROXY_APP_KEY", "app-key"),
                patch(f"{self.PR}.get_async_session", new=_no_async_session),
                patch(
                    f"{repositories}.application_repository.application_repository.aget_active_by_name_case_insensitive",
                    new=AsyncMock(return_value=SimpleNamespace(name="team-a")),
                ),
                patch(
                    f"{repositories}.user_project_repository.user_project_repository.aget_by_user_and_project",
                    new=AsyncMock(return_value=MagicMock()),
                ),
                patch(f"{self.PR}.resolve_litellm_user_credentials", side_effect=funding.own_key),
                patch(f"{self.PR}.get_premium_username", return_value=None),
                patch(f"{self.PR}._probe_project_budget_scopes", new=funding.scopes),
                patch(f"{self.PR}.ensure_project_member_runtime_ready", new=AsyncMock()),
                patch(f"{self.PR}.budget_resolution_service", funding),
                patch(
                    f"{self.PR}.budget_service.get_all_category_budget_ids_for_request",
                    new=AsyncMock(return_value={"cli": "cli-budget"}),
                ),
                patch(f"{self.PR}.budget_service.track_proxy_budget_assignment_for_request", new=AsyncMock()),
                patch(f"{self.PR}.guard_personal_charge", new=AsyncMock()),
                patch(f"{self.PR}.check_user_budget", return_value=None),
                patch(f"{self.PR}.get_llm_proxy_client", return_value=client),
            ):
                stack.enter_context(context)
            track = stack.enter_context(patch(f"{self.PR}.LLMProxyMonitoringService.track_proxy_metrics"))
            response = await _proxy_to_llm_proxy(
                request=request, user=user, endpoint="/v1/models", background_tasks=background_tasks
            )
            await background_tasks()
        listed = [entry["id"] for entry in json.loads(response.body)["data"]]
        return listed, track.call_args.kwargs["request_info"]

    @pytest.mark.parametrize(
        ("funded", "payer"),
        [
            pytest.param(["team-a", "team-d"], "team-a", id="header-project-pays"),
            pytest.param(["team-d"], "team-d", id="default-project-pays"),
            pytest.param([], "alice@example.com", id="personal-budget-pays"),
        ],
    )
    @pytest.mark.asyncio
    async def test_models_list_is_the_named_projects_whoever_pays(self, cohort, projects, funded, payer):
        projects["team-a"] = (["opus-dep", "sy-out"], "opus-dep")
        projects["team-d"] = (["sonnet-dep"], "sonnet-dep")
        cohort({"haiku"})

        listed, request_info = await self._list_models(_Funding(funded=funded))

        assert listed == ["opus", "sy-out"]
        assert request_info[PROJECT] == payer

    @pytest.mark.asyncio
    async def test_models_list_ignores_the_project_list_without_a_cohort_limit(self, cohort, projects):
        projects["team-a"] = (["opus-dep"], "opus-dep")
        cohort(None)

        listed, _ = await self._list_models(_Funding(funded=["team-a"]))

        assert listed == ["haiku", "sonnet", "opus", "gpt", "sy-ok", "sy-out", "sy-judged"]

    @pytest.mark.usefixtures("unreadable_cohort")
    @pytest.mark.asyncio
    async def test_models_list_is_503_when_the_cohort_cannot_be_read_although_a_list_decides(self, projects):
        projects["team-a"] = (["opus-dep"], "opus-dep")

        with pytest.raises(HTTPException) as caught:
            await self._list_models(_Funding(funded=["team-a"]))

        assert caught.value.status_code == 503
