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

import hashlib
import hmac
from unittest.mock import MagicMock, patch

import pytest
from fastapi import HTTPException, Request

from codemie.service.monitoring.webhook_monitoring_service import WebhookMonitoringService
from codemie.service.settings.settings import SettingsService
from codemie.service.workflow_service import WorkflowService
from codemie.triggers.bindings import webhook_json_path_filter
from codemie.triggers.bindings.webhook import ResourceType, WebhookService


class TestGitHubWebhookIntegration:
    """Integration tests for complete GitHub webhook processing flow."""

    @pytest.fixture
    def github_webhook_secret(self):
        """GitHub webhook secret for testing."""
        return "test-github-webhook-secret-12345"

    @pytest.fixture
    def webhook_payload(self):
        """Sample GitHub PR webhook payload."""
        return b'{"action": "opened", "number": 42, "pull_request": {"id": 1}}'

    @pytest.fixture
    def create_github_webhook_request(self, webhook_payload, github_webhook_secret):
        """Factory to create GitHub webhook requests with valid signatures."""

        def _create_request(secret=None, tamper_signature=False, tamper_payload=False):
            request = MagicMock(spec=Request)

            actual_secret = secret or github_webhook_secret
            actual_payload = b'{"action": "closed"}' if tamper_payload else webhook_payload

            # Calculate signature
            signature = hmac.new(
                actual_secret.encode('utf-8'),
                webhook_payload,  # Always use original for signature
                hashlib.sha256,
            ).hexdigest()

            if tamper_signature:
                signature = "tampered_signature_12345"

            request.headers = {
                "X-Hub-Signature-256": f"sha256={signature}",
                "X-GitHub-Event": "pull_request",
                "X-GitHub-Delivery": "12345-67890-abcdef",
                "User-Agent": "GitHub-Hookshot/abc123",
                "Content-Type": "application/json",
            }
            return request, actual_payload

        return _create_request

    @pytest.fixture
    def github_webhook_setting(self, github_webhook_secret):
        """Webhook settings configured for GitHub signature verification."""
        setting = MagicMock()
        webhook_id = "github-pr-webhook-123"

        setting.credential.side_effect = lambda key: {
            "webhook_id": webhook_id,
            WebhookService.GITHUB_WEBHOOK_SECRET: github_webhook_secret,
            WebhookService.GITHUB_EVENT_FILTER: "pull_request,push",
            WebhookService.GITHUB_REQUIRE_SHA256: True,
            WebhookService.RESOURCE_TYPE: ResourceType.WORKFLOW.value,
            WebhookService.RESOURCE_ID: "pr-review-workflow-456",
            WebhookService.IS_ENABLED: True,
            WebhookService.SECURE_HEADER_NAME: None,
            WebhookService.SECURE_HEADER_VALUE: None,
        }.get(key)

        setting.project_name = "test-project"
        setting.user_id = "user-123"
        setting.alias = "GitHub PR Webhook"

        return setting

    @pytest.mark.asyncio
    async def test_github_webhook_success_flow(self, create_github_webhook_request, github_webhook_setting):
        """Test successful GitHub webhook processing with signature verification."""
        webhook_id = "github-pr-webhook-123"
        request, raw_payload = create_github_webhook_request()
        background_tasks = MagicMock()

        workflow = MagicMock()
        workflow.created_by.user_id = "user-123"
        workflow.created_by.name = "Test User"
        workflow.created_by.username = "testuser"
        workflow.project = "test-project"

        with patch.object(SettingsService, 'retrieve_setting', return_value=github_webhook_setting):
            with patch.object(WorkflowService, 'get_workflow', return_value=workflow):
                with patch('codemie.rest_api.routers.utils.run_in_thread_pool'):
                    response = WebhookService.invoke_webhook_logic(request, webhook_id, background_tasks, raw_payload)

                    assert response.message == WebhookService.WEBHOOK_INVOKED_SUCCESSFULLY
                    background_tasks.add_task.assert_called_once()

    @pytest.mark.asyncio
    async def test_github_webhook_invalid_signature_rejected(
        self, create_github_webhook_request, github_webhook_setting
    ):
        """Test that webhooks with invalid signatures are rejected."""
        webhook_id = "github-pr-webhook-123"
        request, raw_payload = create_github_webhook_request(tamper_signature=True)
        background_tasks = MagicMock()

        with patch.object(SettingsService, 'retrieve_setting', return_value=github_webhook_setting):
            with pytest.raises(HTTPException) as exc_info:
                WebhookService.invoke_webhook_logic(request, webhook_id, background_tasks, raw_payload)

            assert exc_info.value.status_code == 401
            assert "Invalid" in exc_info.value.detail

    @pytest.mark.asyncio
    async def test_github_webhook_tampered_payload_rejected(
        self, create_github_webhook_request, github_webhook_setting
    ):
        """Test that webhooks with tampered payloads are rejected."""
        webhook_id = "github-pr-webhook-123"
        request, raw_payload = create_github_webhook_request(tamper_payload=True)
        background_tasks = MagicMock()

        with patch.object(SettingsService, 'retrieve_setting', return_value=github_webhook_setting):
            with pytest.raises(HTTPException) as exc_info:
                WebhookService.invoke_webhook_logic(request, webhook_id, background_tasks, raw_payload)

            assert exc_info.value.status_code == 401

    @pytest.mark.asyncio
    async def test_github_webhook_event_filtering(self, create_github_webhook_request, github_webhook_setting):
        """An event type outside the configured filter is still rejected with HTTP 400
        (behavior unchanged from before the JSON-path filter was added)."""
        webhook_id = "github-pr-webhook-123"
        request, raw_payload = create_github_webhook_request()
        background_tasks = MagicMock()

        request.headers["X-GitHub-Event"] = "release"  # Not in allowed: pull_request,push

        with patch.object(SettingsService, 'retrieve_setting', return_value=github_webhook_setting):
            with pytest.raises(HTTPException) as exc_info:
                WebhookService.invoke_webhook_logic(request, webhook_id, background_tasks, raw_payload)

        assert exc_info.value.status_code == 400
        background_tasks.add_task.assert_not_called()

    @staticmethod
    def _with_json_path_filter(setting, expression):
        """Return a new credential side_effect overlaying GITHUB_JSON_PATH_FILTER
        onto the fixture's existing lookups, without recursing into itself."""
        base_side_effect = setting.credential.side_effect

        def _side_effect(key):
            if key == WebhookService.GITHUB_JSON_PATH_FILTER:
                return expression
            return base_side_effect(key)

        return _side_effect

    @pytest.mark.asyncio
    async def test_github_webhook_json_path_filter_no_match_acks_200(
        self, create_github_webhook_request, github_webhook_setting
    ):
        """A configured JSON-path filter that doesn't match must ACK 200, not dispatch."""
        webhook_id = "github-pr-webhook-123"
        request, raw_payload = create_github_webhook_request()
        background_tasks = MagicMock()

        github_webhook_setting.credential.side_effect = self._with_json_path_filter(
            github_webhook_setting, "$[?(@.action=='closed')]"
        )

        with patch.object(SettingsService, 'retrieve_setting', return_value=github_webhook_setting):
            response = WebhookService.invoke_webhook_logic(request, webhook_id, background_tasks, raw_payload)

            assert response.message == WebhookService.WEBHOOK_EVENT_FILTERED
            background_tasks.add_task.assert_not_called()

    @pytest.mark.asyncio
    async def test_github_webhook_json_path_filter_compile_error_tagged_distinctly(
        self, create_github_webhook_request, github_webhook_setting
    ):
        """CR-007/CR-009: a filter that fails to (re)compile at evaluation time must
        ACK 200 like a genuine no-match, but the verification metric must tag it
        with a distinct error_cause so it doesn't masquerade as a legitimate
        non-match in monitoring."""
        webhook_id = "github-pr-webhook-123"
        request, raw_payload = create_github_webhook_request()
        background_tasks = MagicMock()

        # A filter expression that could not have passed save-time validation
        # (compile_filter would reject it) simulates a persisted expression that
        # later fails to recompile, e.g. after a library upgrade — see CR-004/CR-007.
        github_webhook_setting.credential.side_effect = self._with_json_path_filter(
            github_webhook_setting, "$[?(unterminated"
        )

        with patch.object(SettingsService, 'retrieve_setting', return_value=github_webhook_setting):
            with patch.object(WebhookMonitoringService, 'send_webhook_invocation_metric') as mock_metric:
                response = WebhookService.invoke_webhook_logic(request, webhook_id, background_tasks, raw_payload)

        assert response.message == WebhookService.WEBHOOK_EVENT_FILTERED
        background_tasks.add_task.assert_not_called()

        json_path_calls = [
            call
            for call in mock_metric.call_args_list
            if "github_json_path_filter" in call.kwargs["additional_attributes"].get("error_cause", "")
        ]
        assert len(json_path_calls) == 1
        assert (
            json_path_calls[0].kwargs["additional_attributes"]["error_cause"] == "github_json_path_filter_compile_error"
        )

    @pytest.mark.asyncio
    async def test_github_webhook_json_path_filter_match_dispatches(
        self, create_github_webhook_request, github_webhook_setting
    ):
        """A configured JSON-path filter that matches must dispatch normally."""
        webhook_id = "github-pr-webhook-123"
        request, raw_payload = create_github_webhook_request()
        background_tasks = MagicMock()

        github_webhook_setting.credential.side_effect = self._with_json_path_filter(
            github_webhook_setting, "$[?(@.action=='opened')]"
        )

        workflow = MagicMock()
        workflow.created_by.user_id = "user-123"
        workflow.created_by.name = "Test User"
        workflow.created_by.username = "testuser"
        workflow.project = "test-project"

        with patch.object(SettingsService, 'retrieve_setting', return_value=github_webhook_setting):
            with patch.object(WorkflowService, 'get_workflow', return_value=workflow):
                with patch('codemie.rest_api.routers.utils.run_in_thread_pool'):
                    response = WebhookService.invoke_webhook_logic(request, webhook_id, background_tasks, raw_payload)

                    assert response.message == WebhookService.WEBHOOK_INVOKED_SUCCESSFULLY
                    background_tasks.add_task.assert_called_once()

    @pytest.mark.asyncio
    async def test_github_webhook_json_path_filter_oversized_payload_not_dispatched(
        self, create_github_webhook_request, github_webhook_setting, monkeypatch
    ):
        """A payload too large for the JSON-path filter to evaluate fails closed:
        ACKed with 200, not dispatched, and tagged distinctly in the metric."""
        monkeypatch.setattr(webhook_json_path_filter, "MAX_FILTER_PAYLOAD_BYTES", 10)

        webhook_id = "github-pr-webhook-123"
        request, raw_payload = create_github_webhook_request()
        background_tasks = MagicMock()

        github_webhook_setting.credential.side_effect = self._with_json_path_filter(
            github_webhook_setting, "$[?(@.action=='opened')]"
        )

        with patch.object(SettingsService, 'retrieve_setting', return_value=github_webhook_setting):
            with patch.object(WebhookMonitoringService, 'send_webhook_invocation_metric') as mock_metric:
                response = WebhookService.invoke_webhook_logic(request, webhook_id, background_tasks, raw_payload)

        assert response.message == WebhookService.WEBHOOK_EVENT_FILTERED
        background_tasks.add_task.assert_not_called()

        causes = [
            call.kwargs.get("additional_attributes", {}).get("error_cause") for call in mock_metric.call_args_list
        ]
        assert "github_json_path_filter_payload_too_large" in causes

    @pytest.mark.asyncio
    async def test_github_webhook_both_filters_and_semantics(
        self, create_github_webhook_request, github_webhook_setting
    ):
        """The event-type filter and the JSON-path filter are AND'd: either one
        failing must skip dispatch (JSON-path: 200 ACK; event type: 400)."""
        webhook_id = "github-pr-webhook-123"
        background_tasks = MagicMock()

        # Event filter passes ("pull_request" is allowed), JSON-path filter fails.
        request, raw_payload = create_github_webhook_request()
        github_webhook_setting.credential.side_effect = self._with_json_path_filter(
            github_webhook_setting, "$[?(@.action=='closed')]"
        )
        with patch.object(SettingsService, 'retrieve_setting', return_value=github_webhook_setting):
            response = WebhookService.invoke_webhook_logic(request, webhook_id, background_tasks, raw_payload)
            assert response.message == WebhookService.WEBHOOK_EVENT_FILTERED
            background_tasks.add_task.assert_not_called()

        # Event filter fails ("release" not allowed), JSON-path filter would pass.
        request2, raw_payload2 = create_github_webhook_request()
        request2.headers["X-GitHub-Event"] = "release"
        github_webhook_setting.credential.side_effect = self._with_json_path_filter(
            github_webhook_setting, "$[?(@.action=='opened')]"
        )
        with patch.object(SettingsService, 'retrieve_setting', return_value=github_webhook_setting):
            with pytest.raises(HTTPException) as exc_info:
                WebhookService.invoke_webhook_logic(request2, webhook_id, background_tasks, raw_payload2)
            assert exc_info.value.status_code == 400
            background_tasks.add_task.assert_not_called()

    @pytest.mark.asyncio
    async def test_github_webhook_missing_secret_config(self, create_github_webhook_request):
        """Test that webhook without secret falls back to no-security mode (logs warning)."""
        webhook_id = "github-pr-webhook-123"
        request, raw_payload = create_github_webhook_request()
        background_tasks = MagicMock()

        # Setting without GitHub secret (but has GitHub headers)
        setting = MagicMock()
        setting.credential.side_effect = lambda key: {
            "webhook_id": webhook_id,
            WebhookService.GITHUB_WEBHOOK_SECRET: None,  # No secret configured!
            WebhookService.RESOURCE_TYPE: ResourceType.WORKFLOW.value,
            WebhookService.RESOURCE_ID: "workflow-123",
            WebhookService.IS_ENABLED: True,
            WebhookService.SECURE_HEADER_NAME: None,
            WebhookService.SECURE_HEADER_VALUE: None,
        }.get(key)
        setting.project_name = "test-project"
        setting.user_id = "user-123"
        setting.alias = "Test Webhook"

        # Mock WorkflowService to avoid DB calls
        workflow = MagicMock()
        workflow.created_by.user_id = "user-123"
        workflow.created_by.name = "Test User"
        workflow.created_by.username = "testuser"
        workflow.project = "test-project"

        with patch.object(SettingsService, 'retrieve_setting', return_value=setting):
            with patch.object(WorkflowService, 'get_workflow', return_value=workflow):
                with patch('codemie.rest_api.routers.utils.run_in_thread_pool'):
                    # Should succeed (falls back to no-security mode with warning)
                    response = WebhookService.invoke_webhook_logic(request, webhook_id, background_tasks, raw_payload)

                    # Webhook is allowed (backward compatibility) but logs warning
                    assert response.message == WebhookService.WEBHOOK_INVOKED_SUCCESSFULLY

    @pytest.mark.asyncio
    async def test_github_webhook_with_secret_requires_valid_signature(
        self, create_github_webhook_request, github_webhook_secret
    ):
        """Test that when GitHub secret IS configured, invalid signatures are rejected."""
        webhook_id = "github-pr-webhook-123"
        request, raw_payload = create_github_webhook_request(tamper_signature=True)  # Invalid signature
        background_tasks = MagicMock()

        # Setting WITH GitHub secret
        setting = MagicMock()
        setting.credential.side_effect = lambda key: {
            "webhook_id": webhook_id,
            WebhookService.GITHUB_WEBHOOK_SECRET: github_webhook_secret,  # Secret IS configured
            WebhookService.RESOURCE_TYPE: ResourceType.WORKFLOW.value,
            WebhookService.RESOURCE_ID: "workflow-123",
            WebhookService.IS_ENABLED: True,
            WebhookService.SECURE_HEADER_NAME: None,
            WebhookService.SECURE_HEADER_VALUE: None,
        }.get(key)
        setting.project_name = "test-project"
        setting.user_id = "user-123"
        setting.alias = "Test Webhook"

        with patch.object(SettingsService, 'retrieve_setting', return_value=setting):
            # Should raise 401 because signature is invalid
            with pytest.raises(HTTPException) as exc_info:
                WebhookService.invoke_webhook_logic(request, webhook_id, background_tasks, raw_payload)

            assert exc_info.value.status_code == 401
            assert "Invalid" in exc_info.value.detail

    def test_github_secret_configured_without_github_headers_rejected(self, github_webhook_setting):
        """Bypass regression: github_webhook_secret configured but the request
        has no GitHub-identifying headers at all must still be rejected (401)."""
        request = MagicMock(spec=Request)
        request.headers = {"User-Agent": "curl/8.0"}
        with pytest.raises(HTTPException) as exc_info:
            WebhookService.verify_security_header(request, github_webhook_setting, b"{}")
        assert exc_info.value.status_code == 401

    def test_github_secret_configured_with_legacy_header_workaround_dispatches(self, github_webhook_secret):
        """Documented workaround: github_webhook_secret + legacy header both
        configured, GitHub headers absent, legacy header valid -> still
        dispatches."""
        setting = MagicMock()
        setting.credential.side_effect = lambda key: {
            "webhook_id": "github-pr-webhook-123",
            WebhookService.GITHUB_WEBHOOK_SECRET: github_webhook_secret,
            WebhookService.SECURE_HEADER_NAME: "X-Secure",
            WebhookService.SECURE_HEADER_VALUE: "expected",
        }.get(key)
        setting.project_name = "test-project"
        setting.user_id = "user-123"
        setting.alias = "Test Webhook"

        request = MagicMock(spec=Request)
        request.headers = {"User-Agent": "curl/8.0", "X-Secure": "expected"}
        assert WebhookService.verify_security_header(request, setting, b"{}") is True

    def test_dual_secret_configured_without_headers_reports_both_methods(self, github_webhook_secret):
        """Bug regression: when both github_webhook_secret and gitlab_token are
        configured and the request matches neither provider shape, the emitted
        verification_method must not mislabel the failure as github-only —
        it must reflect that both methods were attempted."""
        setting = MagicMock()
        setting.credential.side_effect = lambda key: {
            "webhook_id": "dual-secret-webhook-123",
            WebhookService.GITHUB_WEBHOOK_SECRET: github_webhook_secret,
            WebhookService.GITLAB_WEBHOOK_TOKEN: "test-gitlab-token",
        }.get(key)
        setting.project_name = "test-project"
        setting.user_id = "user-123"
        setting.alias = "Dual Secret Webhook"

        request = MagicMock(spec=Request)
        request.headers = {"User-Agent": "curl/8.0"}

        with patch.object(WebhookService, '_send_verification_metric') as mock_metric:
            with pytest.raises(HTTPException) as exc_info:
                WebhookService.verify_security_header(request, setting, b"{}")
            assert exc_info.value.status_code == 401

        assert mock_metric.call_count == 1
        reported_method = mock_metric.call_args.kwargs["verification_method"]
        assert "github_signature" in reported_method
        assert "gitlab_token" in reported_method


class TestBackwardCompatibility:
    """Test that legacy webhooks continue to work."""

    @pytest.mark.asyncio
    async def test_legacy_header_auth_still_works(self):
        """Test that existing webhooks with custom headers still work."""
        webhook_id = "legacy-webhook-123"

        request = MagicMock(spec=Request)
        request.headers = {"X-Custom-Token": "my-secret-token"}
        background_tasks = MagicMock()
        raw_payload = b'{"data": "test"}'

        setting = MagicMock()
        setting.credential.side_effect = lambda key: {
            "webhook_id": webhook_id,
            WebhookService.SECURE_HEADER_NAME: "X-Custom-Token",
            WebhookService.SECURE_HEADER_VALUE: "my-secret-token",
            WebhookService.GITHUB_WEBHOOK_SECRET: None,
            WebhookService.RESOURCE_TYPE: ResourceType.ASSISTANT.value,
            WebhookService.RESOURCE_ID: "assistant-789",
            WebhookService.IS_ENABLED: True,
        }.get(key)
        setting.project_name = "legacy-project"
        setting.user_id = "user-456"
        setting.alias = "Legacy Webhook"

        assistant = MagicMock()
        assistant.created_by.id = "user-456"
        assistant.project = "legacy-project"

        with patch.object(SettingsService, 'retrieve_setting', return_value=setting):
            with patch('codemie.triggers.bindings.webhook.validate_assistant', return_value=assistant):
                with patch('codemie.rest_api.routers.utils.run_in_thread_pool'):
                    response = WebhookService.invoke_webhook_logic(request, webhook_id, background_tasks, raw_payload)

                    assert response.message == WebhookService.WEBHOOK_INVOKED_SUCCESSFULLY

    @pytest.mark.asyncio
    async def test_no_security_logs_warning(self):
        """Test that webhooks without security log warning but still work."""
        webhook_id = "insecure-webhook"

        request = MagicMock(spec=Request)
        request.headers = {}
        background_tasks = MagicMock()
        raw_payload = b'{}'

        setting = MagicMock()
        setting.credential.side_effect = lambda key: {
            "webhook_id": webhook_id,
            WebhookService.GITHUB_WEBHOOK_SECRET: None,
            WebhookService.SECURE_HEADER_NAME: None,
            WebhookService.SECURE_HEADER_VALUE: None,
            WebhookService.RESOURCE_TYPE: ResourceType.ASSISTANT.value,
            WebhookService.RESOURCE_ID: "assistant-123",
            WebhookService.IS_ENABLED: True,
        }.get(key)
        setting.project_name = "test"
        setting.user_id = "user"
        setting.alias = "Insecure Webhook"

        assistant = MagicMock()
        assistant.created_by.id = "user"
        assistant.project = "test"

        with patch.object(SettingsService, 'retrieve_setting', return_value=setting):
            with patch('codemie.triggers.bindings.webhook.validate_assistant', return_value=assistant):
                with patch('codemie.rest_api.routers.utils.run_in_thread_pool'):
                    response = WebhookService.invoke_webhook_logic(request, webhook_id, background_tasks, raw_payload)

                    assert response.message == WebhookService.WEBHOOK_INVOKED_SUCCESSFULLY


class TestSecurityRequirements:
    """Test that security requirements are enforced correctly."""

    @pytest.mark.asyncio
    async def test_all_webhooks_checked(self, github_webhook_secret="test-secret"):
        """Verify that ALL webhook requests go through security verification."""
        webhook_id = "test-webhook"

        request = MagicMock(spec=Request)
        raw_payload = b'{"test": "data"}'
        signature = hmac.new(github_webhook_secret.encode('utf-8'), raw_payload, hashlib.sha256).hexdigest()
        request.headers = {
            "X-Hub-Signature-256": f"sha256={signature}",
            "X-GitHub-Event": "push",
        }
        background_tasks = MagicMock()

        setting = MagicMock()
        setting.credential.side_effect = lambda key: {
            "webhook_id": webhook_id,
            WebhookService.GITHUB_WEBHOOK_SECRET: github_webhook_secret,
            WebhookService.RESOURCE_TYPE: ResourceType.WORKFLOW.value,
            WebhookService.RESOURCE_ID: "workflow-id",
            WebhookService.IS_ENABLED: True,
        }.get(key)
        setting.project_name = "test"
        setting.user_id = "user"
        setting.alias = "Test"

        workflow = MagicMock()
        workflow.created_by.user_id = "user"
        workflow.created_by.name = "User"
        workflow.created_by.username = "user"
        workflow.project = "test"

        with patch.object(SettingsService, 'retrieve_setting', return_value=setting):
            with patch.object(WorkflowService, 'get_workflow', return_value=workflow):
                with patch('codemie.rest_api.routers.utils.run_in_thread_pool'):
                    # Should succeed - signature is valid
                    response = WebhookService.invoke_webhook_logic(request, webhook_id, background_tasks, raw_payload)
                    assert response.message == WebhookService.WEBHOOK_INVOKED_SUCCESSFULLY

    @pytest.mark.asyncio
    async def test_invalid_requests_rejected(self, github_webhook_secret="test-secret"):
        """Verify that invalid webhook requests are rejected."""
        webhook_id = "test-webhook"

        request = MagicMock(spec=Request)
        request.headers = {
            "X-Hub-Signature-256": "sha256=invalid_signature",
            "X-GitHub-Event": "push",
        }
        background_tasks = MagicMock()
        raw_payload = b'{"test": "data"}'

        setting = MagicMock()
        setting.credential.side_effect = lambda key: {
            "webhook_id": webhook_id,
            WebhookService.GITHUB_WEBHOOK_SECRET: github_webhook_secret,
            WebhookService.RESOURCE_TYPE: ResourceType.WORKFLOW.value,
            WebhookService.RESOURCE_ID: "workflow-id",
            WebhookService.IS_ENABLED: True,
        }.get(key)
        setting.project_name = "test"
        setting.user_id = "user"
        setting.alias = "Test"

        with patch.object(SettingsService, 'retrieve_setting', return_value=setting):
            with pytest.raises(HTTPException) as exc_info:
                WebhookService.invoke_webhook_logic(request, webhook_id, background_tasks, raw_payload)

            # Invalid request should be rejected with 401
            assert exc_info.value.status_code == 401
