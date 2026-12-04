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

import json
from unittest.mock import AsyncMock, patch, MagicMock

import pytest
from fastapi import status
from sqlalchemy.exc import IntegrityError

from codemie.configs.llm_config import LLMModel, ModelStatus
from codemie.core.constants import SENSITIVE_VALUE_MASK
from codemie_tools.base.models import ToolKit
from codemie.core.exceptions import (
    ExtendedHTTPException,
    MCPAuthenticationRequiredException,
    ModelNotSelectableError,
    ValidationException,
)
from codemie.service.security.token_providers.base_provider import BrokerAuthRequiredException
from codemie.core.models import AssistantChatRequest
from codemie.rest_api.models.assistant import Assistant, ToolDetails, ToolKitDetails
from codemie.rest_api.models.guardrail import GuardrailEntity, GuardrailSource
from codemie.rest_api.models.toolkit_governance_policy import ToolkitGovernancePolicy, ToolkitPolicyEntry
from codemie.rest_api.models.assistant import PromptVariable
from codemie.rest_api.routers.assistant._ask import _ask_assistant, _ask_virtual_assistant
from codemie.service.assistant.sensitive_prompt_variables import restore_existing_encrypted_values
from codemie.rest_api.security.user import User
from codemie.service.spend.origin_context import current_origin
from codemie.service.spend.traffic_class import TrafficOrigin


@pytest.fixture
def mock_user():
    """Create a mock user for testing."""
    user = MagicMock(spec=User)
    user.id = "user-123"
    user.username = "testuser"
    user.name = "Test User"
    user.is_admin = False
    user.admin_project_names = ["test-project"]
    return user


@pytest.fixture
def mock_assistant():
    """Create a mock assistant for testing."""
    assistant = MagicMock(spec=Assistant)
    assistant.id = "assistant-123"
    assistant.project = "test-project"
    assistant.name = "Test Assistant"
    assistant.description = "Test Description"
    assistant.system_prompt = "Test Prompt"
    assistant.toolkits = []
    return assistant


class TestAskAssistantWithGuardrails:
    """Tests for _ask_assistant method with guardrail functionality."""

    @patch("codemie.rest_api.routers.assistant._ask.assistant_user_interaction_service.record_usage")
    @patch("codemie.rest_api.routers.assistant._ask.request_summary_manager.create_request_summary")
    @patch("codemie.rest_api.routers.utils.Ability")
    @patch("codemie.rest_api.routers.assistant._ask.GuardrailService.apply_guardrails_for_entity")
    @patch("codemie.rest_api.routers.assistant._ask.get_request_handler")
    def test_applies_guardrails_to_input_text(
        self,
        mock_get_handler,
        mock_apply_guardrails,
        mock_ability,
        mock_request_summary,
        mock_record_usage,
        mock_user,
        mock_assistant,
    ):
        """Test that guardrails are applied to user input before processing."""
        mock_assistant.id = "assistant-123"
        mock_assistant.project = "test-project"

        # Mock ability check
        mock_ability_instance = MagicMock()
        mock_ability_instance.can.return_value = True
        mock_ability.return_value = mock_ability_instance

        # Mock guardrail service to return modified text
        mock_apply_guardrails.return_value = ("Modified input text", None)

        # Mock request handler
        mock_handler = MagicMock()
        mock_handler.process_request.return_value = {"response": "success"}
        mock_get_handler.return_value = mock_handler

        # Create request with text
        request = AssistantChatRequest(
            text="Original input text",
            workflow_execution_id=None,
            version=None,
            sub_assistants_versions={},
        )
        raw_request = MagicMock()
        raw_request.state.uuid = "test-uuid"
        background_tasks = MagicMock()

        _ask_assistant(mock_assistant, raw_request, request, mock_user, background_tasks)

        # Verify guardrail was called with correct parameters
        mock_apply_guardrails.assert_called_once_with(
            GuardrailEntity.ASSISTANT,
            "assistant-123",
            "test-project",
            "Original input text",
            GuardrailSource.INPUT,
        )

        # Verify request text was modified
        assert request.text == "Modified input text"

        # Verify processing continued with modified text
        mock_handler.process_request.assert_called_once()

    @patch("codemie.rest_api.routers.utils.Ability")
    @patch("codemie.rest_api.routers.assistant._ask.GuardrailService.apply_guardrails_for_entity")
    def test_raises_exception_when_guardrails_block_content(
        self, mock_apply_guardrails, mock_ability, mock_user, mock_assistant
    ):
        """Test that blocked content raises ExtendedHTTPException."""
        mock_assistant.id = "assistant-123"
        mock_assistant.project = "test-project"

        # Mock ability check
        mock_ability_instance = MagicMock()
        mock_ability_instance.can.return_value = True
        mock_ability.return_value = mock_ability_instance

        # Mock guardrail service to return blocked content
        blocked_reasons = [
            {"policy": "contentPolicy", "type": "HATE", "reason": "BLOCKED"},
            {"policy": "topicPolicy", "type": "POLITICS", "reason": "BLOCKED"},
        ]
        mock_apply_guardrails.return_value = ("BLOCKED", blocked_reasons)

        request = AssistantChatRequest(text="Blocked input text")
        raw_request = MagicMock()
        raw_request.state.uuid = "test-uuid"
        background_tasks = MagicMock()

        with pytest.raises(ExtendedHTTPException) as exc_info:
            _ask_assistant(mock_assistant, raw_request, request, mock_user, background_tasks)

        assert exc_info.value.code == 422
        assert "Request blocked by guardrails" in exc_info.value.message
        assert "HATE" in exc_info.value.details
        assert "POLITICS" in exc_info.value.details

    @patch("codemie.rest_api.routers.assistant._ask.assistant_user_interaction_service.record_usage")
    @patch("codemie.rest_api.routers.assistant._ask.request_summary_manager.create_request_summary")
    @patch("codemie.rest_api.routers.utils.Ability")
    @patch("codemie.rest_api.routers.assistant._ask.GuardrailService.apply_guardrails_for_entity")
    @patch("codemie.rest_api.routers.assistant._ask.get_request_handler")
    def test_skips_guardrails_when_no_text(
        self,
        mock_get_handler,
        mock_apply_guardrails,
        mock_ability,
        mock_request_summary,
        mock_record_usage,
        mock_user,
        mock_assistant,
    ):
        """Test that guardrails are skipped when request has no text."""
        mock_assistant.id = "assistant-123"

        # Mock ability check
        mock_ability_instance = MagicMock()
        mock_ability_instance.can.return_value = True
        mock_ability.return_value = mock_ability_instance

        mock_handler = MagicMock()
        mock_handler.process_request.return_value = {"response": "success"}
        mock_get_handler.return_value = mock_handler

        # Request without text
        request = AssistantChatRequest(text=None)
        raw_request = MagicMock()
        raw_request.state.uuid = "test-uuid"
        background_tasks = MagicMock()

        _ask_assistant(mock_assistant, raw_request, request, mock_user, background_tasks)

        # Guardrails should not be called
        mock_apply_guardrails.assert_not_called()

    @patch("codemie.rest_api.routers.assistant._ask.assistant_user_interaction_service.record_usage")
    @patch("codemie.rest_api.routers.assistant._ask.request_summary_manager.create_request_summary")
    @patch("codemie.rest_api.routers.utils.Ability")
    @patch("codemie.rest_api.routers.assistant._ask.GuardrailService.apply_guardrails_for_entity")
    @patch("codemie.rest_api.routers.assistant._ask.get_request_handler")
    def test_skips_guardrails_when_no_assistant_id(
        self,
        mock_get_handler,
        mock_apply_guardrails,
        mock_ability,
        mock_request_summary,
        mock_record_usage,
        mock_user,
        mock_assistant,
    ):
        """Test that guardrails are skipped when assistant has no ID."""
        mock_assistant.id = None

        # Mock ability check
        mock_ability_instance = MagicMock()
        mock_ability_instance.can.return_value = True
        mock_ability.return_value = mock_ability_instance

        mock_handler = MagicMock()
        mock_handler.process_request.return_value = {"response": "success"}
        mock_get_handler.return_value = mock_handler

        request = AssistantChatRequest(text="Some text")
        raw_request = MagicMock()
        raw_request.state.uuid = "test-uuid"
        background_tasks = MagicMock()

        _ask_assistant(mock_assistant, raw_request, request, mock_user, background_tasks)

        # Guardrails should not be called
        mock_apply_guardrails.assert_not_called()

    @patch("codemie.rest_api.routers.utils.Ability")
    @patch("codemie.rest_api.routers.assistant._ask.GuardrailService.apply_guardrails_for_entity")
    @patch("codemie.rest_api.routers.assistant._ask.get_request_handler")
    def test_deduplicates_blocked_reasons(
        self, mock_get_handler, mock_apply_guardrails, mock_ability, mock_user, mock_assistant
    ):
        """Test that duplicate blocked reasons are deduplicated."""
        mock_assistant.id = "assistant-123"
        mock_assistant.project = "test-project"

        # Mock ability check
        mock_ability_instance = MagicMock()
        mock_ability_instance.can.return_value = True
        mock_ability.return_value = mock_ability_instance

        # Mock duplicate blocked reasons
        blocked_reasons = [
            {"policy": "contentPolicy", "type": "HATE"},
            {"policy": "contentPolicy", "type": "HATE"},  # Duplicate
            {"policy": "topicPolicy", "type": "POLITICS"},
        ]
        mock_apply_guardrails.return_value = ("BLOCKED", blocked_reasons)

        request = AssistantChatRequest(text="Blocked text")
        raw_request = MagicMock()
        raw_request.state.uuid = "test-uuid"
        background_tasks = MagicMock()

        with pytest.raises(ExtendedHTTPException) as exc_info:
            _ask_assistant(mock_assistant, raw_request, request, mock_user, background_tasks)

        # Check that details only contain unique reasons
        details_str = exc_info.value.details
        assert details_str.count("HATE") == 1  # Should appear only once despite duplicate
        assert "POLITICS" in details_str

    @patch("codemie.rest_api.routers.assistant._ask._save_error")
    @patch("codemie.rest_api.routers.assistant._ask.request_summary_manager.create_request_summary")
    @patch("codemie.rest_api.routers.assistant._ask.assistant_user_interaction_service.record_usage")
    @patch("codemie.rest_api.routers.assistant._ask.get_request_handler")
    def test_reraises_mcp_authentication_required_without_wrapping(
        self,
        mock_get_handler,
        mock_record_usage,
        mock_request_summary,
        mock_save_error,
        mock_user,
        mock_assistant,
    ):
        auth_payload = {
            "error": "authentication_required",
            "servers": [
                {
                    "mcp_config_id": "mcp-1",
                    "mcp_config_name": "GitHub",
                    "mcp_server_name": "GitHub",
                    "auth_config_id": "auth-1",
                    "auth_type": "oauth2",
                    "as_hostname": "login.example.com",
                    "status": "authentication_required",
                    "error_context": None,
                    "initiate_url": "/v1/mcp-auth/oauth2/initiate",
                }
            ],
        }
        auth_error = MCPAuthenticationRequiredException(auth_payload)
        mock_handler = MagicMock()
        mock_handler.process_request.side_effect = auth_error
        mock_get_handler.return_value = mock_handler

        request = AssistantChatRequest(text=None)
        raw_request = MagicMock()
        raw_request.state.uuid = "test-uuid"
        background_tasks = MagicMock()

        with pytest.raises(MCPAuthenticationRequiredException) as exc_info:
            _ask_assistant(mock_assistant, raw_request, request, mock_user, background_tasks)

        assert exc_info.value.payload == auth_payload
        mock_save_error.assert_called_once()
        saved_error_arg = mock_save_error.call_args.args[2]
        assert saved_error_arg is not None
        details_text = saved_error_arg.details or ''
        assert 'GitHub' in details_text or '401' in details_text or 'authentication' in details_text.lower()
        assert 'auth-1' not in details_text
        assert 'initiate' not in details_text

    @patch("codemie.rest_api.routers.assistant._ask._save_error")
    @patch("codemie.rest_api.routers.assistant._ask.request_summary_manager.create_request_summary")
    @patch("codemie.rest_api.routers.assistant._ask._validate_assistant_supports_model_change_and_raise")
    @patch("codemie.rest_api.routers.assistant._ask._validate_assistant_supports_files_and_raise")
    @patch("codemie.rest_api.routers.assistant._ask._validate_remote_entities_and_raise")
    @patch("codemie.rest_api.routers.assistant._ask.get_request_handler")
    def test_virtual_assistant_reraises_mcp_authentication_required_without_wrapping(
        self,
        mock_get_handler,
        mock_validate_remote,
        mock_validate_files,
        mock_validate_model,
        mock_request_summary,
        mock_save_error,
        mock_user,
        mock_assistant,
    ):
        auth_payload = {
            "error": "authentication_required",
            "servers": [
                {
                    "mcp_config_id": "mcp-1",
                    "mcp_config_name": "OneHub",
                    "auth_type": "oauth2",
                    "status": "authentication_required",
                    "error": "insufficient_scope",
                    "recovery_flow_id": "rf-story-7-1",
                    "initiate_url": "/v1/mcp-auth/oauth2/initiate?recovery_flow_id=rf-story-7-1",
                }
            ],
        }
        auth_error = MCPAuthenticationRequiredException(auth_payload)
        mock_handler = MagicMock()
        mock_handler.process_request.side_effect = auth_error
        mock_get_handler.return_value = mock_handler
        mock_assistant.id = None

        request = AssistantChatRequest(text="run")
        raw_request = MagicMock()
        raw_request.state.uuid = "test-uuid"
        background_tasks = MagicMock()

        with pytest.raises(MCPAuthenticationRequiredException) as exc_info:
            _ask_virtual_assistant(mock_assistant, raw_request, request, mock_user, background_tasks)

        assert exc_info.value.payload == auth_payload
        mock_validate_remote.assert_called_once_with(mock_assistant)
        mock_validate_files.assert_called_once_with(mock_assistant, request.file_names)
        mock_validate_model.assert_called_once_with(mock_assistant, request.llm_model)
        mock_save_error.assert_not_called()

    @patch("codemie.rest_api.routers.assistant._ask._save_error")
    @patch("codemie.rest_api.routers.assistant._ask.request_summary_manager.create_request_summary")
    @patch("codemie.rest_api.routers.assistant._ask.assistant_user_interaction_service.record_usage")
    @patch("codemie.rest_api.routers.assistant._ask.get_request_handler")
    def test_ask_assistant_broker_auth_saves_error_and_reraises(
        self,
        mock_get_handler,
        mock_record_usage,
        mock_request_summary,
        mock_save_error,
        mock_user,
        mock_assistant,
    ):
        broker_error = BrokerAuthRequiredException(
            message='broker auth required',
            auth_location='https://auth.example.com/oauth/start',
            details='token exchange returned 401',
        )
        mock_handler = MagicMock()
        mock_handler.process_request.side_effect = broker_error
        mock_get_handler.return_value = mock_handler

        request = AssistantChatRequest(text=None)
        raw_request = MagicMock()
        raw_request.state.uuid = "test-uuid"
        background_tasks = MagicMock()

        with pytest.raises(BrokerAuthRequiredException) as exc_info:
            _ask_assistant(mock_assistant, raw_request, request, mock_user, background_tasks)

        assert exc_info.value is broker_error
        mock_save_error.assert_called_once()
        saved_error_arg = mock_save_error.call_args.args[2]
        assert saved_error_arg is not None
        details_text = (saved_error_arg.details or '') + (saved_error_arg.message or '')
        assert 'auth.example.com' not in details_text
        assert 'oauth/start' not in details_text.lower()
        assert '401' in details_text or 'broker' in details_text.lower() or 'authentication' in details_text.lower()

    @patch("codemie.rest_api.routers.assistant._ask._save_error")
    @patch("codemie.rest_api.routers.assistant._ask.request_summary_manager.create_request_summary")
    @patch("codemie.rest_api.routers.assistant._ask.assistant_user_interaction_service.record_usage")
    @patch("codemie.rest_api.routers.assistant._ask.get_request_handler")
    def test_ask_assistant_mcp_auth_reraises_when_save_error_fails(
        self,
        mock_get_handler,
        mock_record_usage,
        mock_request_summary,
        mock_save_error,
        mock_user,
        mock_assistant,
    ):
        auth_payload = {
            "error": "authentication_required",
            "servers": [{"mcp_server_name": "GitHub", "status": "authentication_required"}],
        }
        auth_error = MCPAuthenticationRequiredException(auth_payload)
        mock_handler = MagicMock()
        mock_handler.process_request.side_effect = auth_error
        mock_get_handler.return_value = mock_handler
        mock_save_error.side_effect = RuntimeError('persist failed')

        request = AssistantChatRequest(text=None)
        raw_request = MagicMock()
        raw_request.state.uuid = "test-uuid"
        background_tasks = MagicMock()

        with pytest.raises(MCPAuthenticationRequiredException) as exc_info:
            _ask_assistant(mock_assistant, raw_request, request, mock_user, background_tasks)

        assert exc_info.value is auth_error
        mock_save_error.assert_called_once()

    @patch("codemie.rest_api.routers.assistant._ask._save_error")
    @patch("codemie.rest_api.routers.assistant._ask.request_summary_manager.create_request_summary")
    @patch("codemie.rest_api.routers.assistant._ask.assistant_user_interaction_service.record_usage")
    @patch("codemie.rest_api.routers.assistant._ask.get_request_handler")
    def test_ask_assistant_broker_auth_reraises_when_save_error_fails(
        self,
        mock_get_handler,
        mock_record_usage,
        mock_request_summary,
        mock_save_error,
        mock_user,
        mock_assistant,
    ):
        broker_error = BrokerAuthRequiredException(
            message='broker auth required',
            auth_location='https://auth.example.com/oauth/start',
            details='token exchange returned 401',
        )
        mock_handler = MagicMock()
        mock_handler.process_request.side_effect = broker_error
        mock_get_handler.return_value = mock_handler
        mock_save_error.side_effect = RuntimeError('persist failed')

        request = AssistantChatRequest(text=None)
        raw_request = MagicMock()
        raw_request.state.uuid = "test-uuid"
        background_tasks = MagicMock()

        with pytest.raises(BrokerAuthRequiredException) as exc_info:
            _ask_assistant(mock_assistant, raw_request, request, mock_user, background_tasks)

        assert exc_info.value is broker_error
        mock_save_error.assert_called_once()

    @patch("codemie.rest_api.routers.assistant._ask._save_error")
    @patch("codemie.rest_api.routers.assistant._ask.request_summary_manager.create_request_summary")
    @patch("codemie.rest_api.routers.assistant._ask.assistant_user_interaction_service.record_usage")
    @patch("codemie.rest_api.routers.assistant._ask.get_request_handler")
    def test_manual_model_401_returns_401_payload_unchanged(
        self,
        mock_get_handler,
        mock_record_usage,
        mock_request_summary,
        mock_save_error,
        mock_user,
        mock_assistant,
    ):
        auth_payload = {
            "error": "authentication_required",
            "servers": [
                {
                    "mcp_config_name": "GitHub",
                    "mcp_server_name": "GitHub",
                    "status": "authentication_required",
                    "error_context": None,
                    "initiate_url": "/v1/mcp-auth/oauth2/initiate",
                }
            ],
        }
        auth_error = MCPAuthenticationRequiredException(auth_payload)
        mock_handler = MagicMock()
        mock_handler.process_request.side_effect = auth_error
        mock_get_handler.return_value = mock_handler

        request = AssistantChatRequest(text="hello")
        raw_request = MagicMock()
        raw_request.state.uuid = "test-uuid"
        background_tasks = MagicMock()

        with pytest.raises(MCPAuthenticationRequiredException) as exc_info:
            _ask_assistant(mock_assistant, raw_request, request, mock_user, background_tasks)

        # Original exception re-raised unwrapped — payload shape and HTTP 401 unchanged
        assert exc_info.value is auth_error
        assert exc_info.value.payload == auth_payload


class TestPrepareAssistantForExecutionWithSkills:
    """Tests for _prepare_assistant_for_execution with runtime skill_ids."""

    def test_runtime_skill_ids_do_not_modify_original_assistant(self, mock_user):
        """
        Test that runtime skill_ids from request are not persisted to the original assistant object.

        This verifies the fix for the bug where skill_ids provided in the request body
        were being saved to the database when they should only be applied during runtime.
        """
        from codemie.rest_api.routers.assistant._ask import _prepare_assistant_for_execution

        # Create an assistant with initial skill_ids
        original_assistant = MagicMock(spec=Assistant)
        original_assistant.id = "assistant-123"
        original_assistant.skill_ids = ["skill-1", "skill-2"]
        original_assistant.version_count = 1
        original_assistant.model_dump = MagicMock(
            return_value={
                "id": "assistant-123",
                "name": "Test Assistant",
                "description": "Test",
                "system_prompt": "Test prompt",
                "project": "test-project",
                "skill_ids": ["skill-1", "skill-2"],
                "toolkits": [],
                "context": [],
                "mcp_servers": [],
                "assistant_ids": [],
                "conversation_starters": [],
                "version_count": 1,
            }
        )

        # Create a request with additional runtime skill_ids
        request = AssistantChatRequest(
            text="Test request",
            skill_ids=["skill-3", "skill-4"],  # Runtime skills that should NOT be persisted
        )

        # Call the function
        execution_assistant = _prepare_assistant_for_execution(original_assistant, request, mock_user)

        # Verify that the execution assistant has merged skill_ids
        assert "skill-1" in execution_assistant.skill_ids
        assert "skill-2" in execution_assistant.skill_ids
        assert "skill-3" in execution_assistant.skill_ids
        assert "skill-4" in execution_assistant.skill_ids

        # IMPORTANT: Verify that the original assistant object was NOT modified
        # This is the key check - the original object should still have only the original skills
        assert original_assistant.skill_ids == ["skill-1", "skill-2"]
        assert "skill-3" not in original_assistant.skill_ids
        assert "skill-4" not in original_assistant.skill_ids

        # Verify that execution_assistant is a different object
        assert execution_assistant is not original_assistant

    def test_no_skill_ids_in_request_preserves_original(self, mock_user):
        """Test that when no skill_ids are in the request, the original assistant is used."""
        from codemie.rest_api.routers.assistant._ask import _prepare_assistant_for_execution

        original_assistant = MagicMock(spec=Assistant)
        original_assistant.id = "assistant-123"
        original_assistant.skill_ids = ["skill-1", "skill-2"]
        original_assistant.version_count = 1

        # Create a request without skill_ids
        request = AssistantChatRequest(text="Test request", skill_ids=None)

        execution_assistant = _prepare_assistant_for_execution(original_assistant, request, mock_user)

        # When no skill_ids are in the request, the original object should be returned
        assert execution_assistant is original_assistant
        assert execution_assistant.skill_ids == ["skill-1", "skill-2"]

    @patch("codemie.rest_api.routers.assistant._ask.AssistantVersionService.apply_version_to_assistant")
    def test_version_request_with_skill_ids_creates_copy(self, mock_apply_version, mock_user):
        """Test that when a version is requested AND skill_ids are provided, a copy is created."""
        from codemie.rest_api.routers.assistant._ask import _prepare_assistant_for_execution

        original_assistant = MagicMock(spec=Assistant)
        original_assistant.id = "assistant-123"
        original_assistant.skill_ids = ["skill-1"]

        # Mock the version service to return a new assistant instance
        versioned_assistant = MagicMock(spec=Assistant)
        versioned_assistant.id = "assistant-123"
        versioned_assistant.skill_ids = ["skill-1"]
        versioned_assistant.version = 2
        versioned_assistant.model_dump = MagicMock(
            return_value={
                "id": "assistant-123",
                "name": "Test Assistant",
                "description": "Test",
                "system_prompt": "Test prompt",
                "project": "test-project",
                "skill_ids": ["skill-1"],
                "toolkits": [],
                "context": [],
                "mcp_servers": [],
                "assistant_ids": [],
                "conversation_starters": [],
                "version": 2,
            }
        )
        mock_apply_version.return_value = versioned_assistant

        # Create a request with version and skill_ids
        request = AssistantChatRequest(text="Test request", version=2, skill_ids=["skill-2", "skill-3"])

        execution_assistant = _prepare_assistant_for_execution(original_assistant, request, mock_user)

        # Verify version service was called
        mock_apply_version.assert_called_once_with(original_assistant, 2)

        # Verify that execution_assistant has merged skill_ids
        assert "skill-1" in execution_assistant.skill_ids
        assert "skill-2" in execution_assistant.skill_ids
        assert "skill-3" in execution_assistant.skill_ids

        # Verify neither the original nor the versioned assistant were modified
        assert original_assistant.skill_ids == ["skill-1"]
        assert versioned_assistant.skill_ids == ["skill-1"]

        # Verify execution_assistant is a different object from both
        assert execution_assistant is not original_assistant
        assert execution_assistant is not versioned_assistant


class TestCreateAssistantSlug:
    """Tests for slug resolution in create_assistant.

    Rule: a client-provided slug is kept verbatim and validated (a per-project
    collision must surface a clear error instead of being silently suffixed); a
    slug the client did NOT provide is derived from the name and auto-resolved
    against collisions with a random suffix.
    """

    def _build_request(self, slug=None, name="Knowledge Companion"):
        from codemie.rest_api.models.assistant import AssistantRequest

        return AssistantRequest(
            name=name,
            description="Test Description",
            system_prompt="Test Prompt",
            project="demo",
            slug=slug,
            llm_model_type="gpt-4o",
            skip_integration_validation=True,
        )

    def _patches(self):
        """Patch the create_assistant collaborators around the slug branch."""
        from codemie.core.models import Application

        # Mock Application with no model whitelist configured (backward compat)
        mock_app = MagicMock()
        mock_app.allowed_models = None
        mock_app.default_model = None

        patches = [
            patch("codemie.rest_api.routers.assistant.management.project_access_check"),
            patch("codemie.rest_api.routers.assistant.management.ensure_application_exists"),
            patch("codemie.service.assistant.assistant_version_service.AssistantVersionService.create_initial_version"),
            patch(
                "codemie.rest_api.routers.assistant.management.GuardrailService.sync_guardrail_assignments_for_entity"
            ),
            patch("codemie.rest_api.routers.assistant.management._track_assistant_management_metric"),
            patch.object(Application, "get_by_id", return_value=mock_app),
        ]
        return patches

    def _run_create(self, request, save_side_effect=None):
        """Invoke create_assistant with collaborators patched; capture the saved slug."""
        from codemie.rest_api.routers.assistant.management import create_assistant

        captured = {}

        def fake_save(self, *args, **kwargs):
            captured["slug"] = self.slug
            if save_side_effect:
                save_side_effect(self)
            return MagicMock()

        user = MagicMock(spec=User)
        user.id = "user-123"
        user.username = "testuser"
        user.name = "Test User"

        ctx_managers = self._patches()
        started = [cm.start() for cm in ctx_managers]
        try:
            with patch.object(Assistant, "save", new=fake_save):
                response = create_assistant(request, user=user)
            return response, captured, started
        finally:
            for cm in ctx_managers:
                cm.stop()

    @patch("codemie.rest_api.routers.assistant.management.AssistantService.ensure_unique_slug")
    def test_provided_slug_kept_and_not_suffixed(self, mock_ensure):
        # Client supplied a slug -> kept verbatim, ensure_unique_slug must NOT run.
        request = self._build_request(slug="my-custom-slug")

        _response, captured, _ = self._run_create(request)

        assert captured["slug"] == "my-custom-slug"
        mock_ensure.assert_not_called()

    def test_provided_slug_collision_surfaces_error(self):
        # A provided slug that collides must fail validation (clear 400) — never suffixed.
        request = self._build_request(slug="taken-slug")

        def raise_validation(_assistant):
            raise ValueError(
                "Slug 'taken-slug' is already used by another assistant in this project. "
                "Slugs must be unique within a project — please choose a different slug."
            )

        with pytest.raises(ExtendedHTTPException) as exc_info:
            self._run_create(request, save_side_effect=raise_validation)

        assert exc_info.value.code == 400
        assert "taken-slug" in exc_info.value.details

    @patch("codemie.rest_api.routers.assistant.management.AssistantService.ensure_unique_slug")
    def test_derived_slug_auto_suffixed_on_collision(self, mock_ensure):
        # No slug provided -> derived from name and run through ensure_unique_slug.
        mock_ensure.return_value = "knowledge-companion_ab12"
        request = self._build_request(slug=None, name="Knowledge Companion")

        _response, captured, _ = self._run_create(request)

        mock_ensure.assert_called_once_with("knowledge-companion", "demo")
        assert captured["slug"] == "knowledge-companion_ab12"

    @patch("codemie.rest_api.routers.assistant.management.AssistantService.ensure_unique_slug")
    def test_no_slug_and_empty_derivation_yields_null(self, mock_ensure):
        # Name without slug-eligible characters -> slug stays NULL, ensure_unique_slug skipped.
        request = self._build_request(slug=None, name="???")

        _response, captured, _ = self._run_create(request)

        assert captured["slug"] is None
        mock_ensure.assert_not_called()

    def test_concurrent_create_integrity_error_maps_to_400(self):
        # Concurrency backstop: two simultaneous creates can both pass the ES uniqueness read and
        # collide only at COMMIT on uq_assistants_project_slug. That IntegrityError must surface as
        # a clean 400 (with the slug), not a raw psycopg2 constraint error.
        request = self._build_request(slug="taken-slug")

        def raise_integrity(_assistant):
            raise IntegrityError(
                "INSERT INTO assistants ...",
                {},
                Exception('duplicate key value violates unique constraint "uq_assistants_project_slug"'),
            )

        with pytest.raises(ExtendedHTTPException) as exc_info:
            self._run_create(request, save_side_effect=raise_integrity)

        assert exc_info.value.code == 400
        assert "taken-slug" in exc_info.value.details

    def test_unrelated_integrity_error_is_not_swallowed_as_slug_conflict(self):
        # A different constraint violation must keep the generic save-error handling, not be
        # mislabeled as a slug conflict.
        request = self._build_request(slug="ok-slug")

        def raise_other_integrity(_assistant):
            raise IntegrityError(
                "INSERT INTO assistants ...",
                {},
                Exception('violates unique constraint "uq_assistants_bedrock_settings"'),
            )

        with pytest.raises(ExtendedHTTPException) as exc_info:
            self._run_create(request, save_side_effect=raise_other_integrity)

        assert "Slug conflict" not in (exc_info.value.message or "")


class TestAssistantMcpGovernance:
    """Regression guard: create/update must reject a violating payload via
    MCPAccessControlService, and admin status must not bypass it (AC1, AC5, AC6, AC7, AC8)."""

    def _request(self, mcp_servers):
        from codemie.rest_api.models.assistant import AssistantRequest

        return AssistantRequest(
            name="Governed Assistant",
            description="d",
            system_prompt="p",
            project="demo",
            llm_model_type="gpt-4o",
            skip_integration_validation=True,
            mcp_servers=mcp_servers,
        )

    def test_create_restricted_mode_rejects_handwritten_server(self):
        from codemie.rest_api.routers.assistant.management import create_assistant
        from codemie.rest_api.models.assistant import MCPServerDetails
        from codemie.core.exceptions import ValidationException

        request = self._request([MCPServerDetails(name="rogue", command="npx", enabled=True)])
        mode = MagicMock()
        mode.is_component_enabled.return_value = True
        user = MagicMock(spec=User)
        user.id = "u1"
        user.is_admin_or_maintainer = True
        # This test is about MCP governance (Stage 2+), not model whitelisting (Stage 1) -
        # stub Stage 1 out so the test's outcome never depends on the real projectModelOverride
        # customer-config flag or on the "demo" project's actual DB-configured allowed_models.
        with (
            patch("codemie.service.mcp.access_control.customer_config", mode),
            patch(
                "codemie.service.llm.model_availability_service.ModelAvailabilityService."
                "validate_model_for_asset_creation"
            ),
        ):
            with pytest.raises(ValidationException, match="rogue") as exc:
                create_assistant(request, user=user)
            assert "mcp_config_id" not in str(exc.value)

    def test_create_admin_user_violating_payload_still_rejected(self):
        # AC7: admin/maintainer is not a bypass for MCP governance — set the flags explicitly on the mock.
        from codemie.rest_api.routers.assistant.management import create_assistant
        from codemie.rest_api.models.assistant import MCPServerDetails
        from codemie.core.exceptions import ValidationException

        request = self._request([MCPServerDetails(name="rogue", command="npx", enabled=True)])
        mode = MagicMock()
        mode.is_component_enabled.return_value = True
        user = MagicMock(spec=User)
        user.id = "u1"
        user.is_admin = True
        user.is_maintainer = True
        user.is_admin_or_maintainer = True
        # Same isolation from Stage 1 model whitelisting as the test above.
        with (
            patch("codemie.service.mcp.access_control.customer_config", mode),
            patch(
                "codemie.service.llm.model_availability_service.ModelAvailabilityService."
                "validate_model_for_asset_creation"
            ),
        ):
            with pytest.raises(ValidationException, match="rogue") as exc:
                create_assistant(request, user=user)
            assert "mcp_config_id" not in str(exc.value)

    def test_update_restricted_mode_rejects_handwritten_server(self):
        from codemie.rest_api.routers.assistant.management import update_assistant
        from codemie.rest_api.models.assistant import MCPServerDetails, Assistant
        from codemie.core.exceptions import ValidationException

        request = self._request([MCPServerDetails(name="rogue", command="npx", enabled=True)])
        mode = MagicMock()
        mode.is_component_enabled.return_value = True
        existing = MagicMock(spec=Assistant)
        existing.project = "demo"
        user = MagicMock(spec=User)
        user.id = "u1"
        user.is_admin_or_maintainer = True
        with (
            patch("codemie.service.mcp.access_control.customer_config", mode),
            patch("codemie.rest_api.routers.assistant.management.project_access_check"),
            patch("codemie.rest_api.routers.assistant.management.get_assistant_by_id_or_raise", return_value=existing),
            patch("codemie.rest_api.routers.assistant.management.check_user_can_access_assistant"),
            patch("codemie.rest_api.routers.assistant.management._validate_remote_entities_and_raise"),
        ):
            with pytest.raises(ValidationException, match="rogue") as exc:
                update_assistant("assistant-1", request, background_tasks=MagicMock(), user=user)
            assert "mcp_config_id" not in str(exc.value)

    def test_create_open_mode_allows_handwritten_server(self):
        # AC8: toggle off, same payload, save succeeds — reuses TestCreateAssistantSlug's
        # _patches()/fake-save shape (Assistant.save patched to a no-op).
        from codemie.rest_api.routers.assistant.management import create_assistant
        from codemie.rest_api.models.assistant import MCPServerDetails, Assistant

        request = self._request([MCPServerDetails(name="ok", command="npx", enabled=True)])
        mode = MagicMock()
        mode.is_component_enabled.return_value = False
        patches = [
            patch("codemie.rest_api.routers.assistant.management.project_access_check"),
            patch("codemie.rest_api.routers.assistant.management.ensure_application_exists"),
            patch("codemie.service.assistant.assistant_version_service.AssistantVersionService.create_initial_version"),
            patch(
                "codemie.rest_api.routers.assistant.management.GuardrailService.sync_guardrail_assignments_for_entity"
            ),
            patch("codemie.rest_api.routers.assistant.management._track_assistant_management_metric"),
        ]
        for p in patches:
            p.start()
        try:
            with (
                patch("codemie.service.mcp.access_control.customer_config", mode),
                patch.object(Assistant, "save", new=lambda self, *a, **kw: None),
                # Isolate from Stage 1 model whitelisting (not under test here) the same way
                # as the restricted-mode tests above - the real projectModelOverride flag/DB
                # state must never decide whether this MCP-governance test passes.
                patch(
                    "codemie.service.llm.model_availability_service.ModelAvailabilityService."
                    "validate_model_for_asset_creation"
                ),
            ):
                user = MagicMock(spec=User, id="u1", username="u1")
                user.name = "u1"
                response = create_assistant(request, user=user)
        finally:
            for p in patches:
                p.stop()
        assert response.message == "Specified assistant saved"


class TestCreateAssistantToolkitGovernance:
    """Toolkit governance policy must be enforced before create_assistant persists anything."""

    def _build_request(self):
        from codemie.rest_api.models.assistant import AssistantRequest

        return AssistantRequest(
            name="Governed Assistant",
            description="Test Description",
            system_prompt="Test Prompt",
            project="demo",
            slug="governed-assistant-slug",
            llm_model_type="gpt-4o",
            skip_integration_validation=True,
        )

    def _patches(self):
        return [
            patch("codemie.rest_api.routers.assistant.management.project_access_check"),
            patch("codemie.rest_api.routers.assistant.management.ensure_application_exists"),
            patch("codemie.service.assistant.assistant_version_service.AssistantVersionService.create_initial_version"),
            patch(
                "codemie.rest_api.routers.assistant.management.GuardrailService.sync_guardrail_assignments_for_entity"
            ),
            patch("codemie.rest_api.routers.assistant.management._track_assistant_management_metric"),
        ]

    def _build_user(self):
        user = MagicMock(spec=User)
        user.id = "user-123"
        user.username = "testuser"
        user.name = "Test User"
        return user

    def test_create_assistant_propagates_validation_exception_and_skips_save(self):
        # enforce_toolkit_policy rejects the request -> ValidationException must propagate
        # out of create_assistant() unwrapped, and Assistant.save must never be reached.
        from codemie.rest_api.routers.assistant.management import create_assistant

        request = self._build_request()
        user = self._build_user()

        ctx_managers = self._patches()
        for cm in ctx_managers:
            cm.start()
        try:
            with (
                patch(
                    "codemie.rest_api.routers.assistant.management.enforce_toolkit_policy",
                    side_effect=ValidationException("Toolkit 'git' is not approved by platform policy."),
                ) as mock_enforce,
                patch.object(Assistant, "save") as mock_save,
            ):
                with pytest.raises(ValidationException):
                    create_assistant(request, user=user)

                mock_enforce.assert_called_once_with(request.toolkits, user)
                mock_save.assert_not_called()
        finally:
            for cm in ctx_managers:
                cm.stop()

    def test_create_assistant_proceeds_when_policy_allows(self):
        # Real enforce_toolkit_policy runs; resolve_toolkit_policy returns None (flag off / no
        # stored policy) -> save proceeds unchanged.
        from codemie.rest_api.routers.assistant.management import create_assistant

        request = self._build_request()
        user = self._build_user()

        ctx_managers = self._patches()
        for cm in ctx_managers:
            cm.start()
        try:
            with (
                patch("codemie.service.toolkit_governance_service.resolve_toolkit_policy", return_value=None),
                patch.object(Assistant, "save") as mock_save,
            ):
                response = create_assistant(request, user=user)
        finally:
            for cm in ctx_managers:
                cm.stop()

        assert response.message == "Specified assistant saved"
        mock_save.assert_called_once()


class TestUpdateAssistantToolkitGovernance:
    """Toolkit governance policy must be enforced before update_assistant persists anything."""

    def _build_request(self):
        from codemie.rest_api.models.assistant import AssistantRequest

        return AssistantRequest(
            name="Governed Assistant",
            description="Test Description",
            system_prompt="Test Prompt",
            project="demo",
            slug="governed-assistant-slug",
            llm_model_type="gpt-4o",
            skip_integration_validation=True,
        )

    def _build_mock_assistant(self):
        assistant = MagicMock(spec=Assistant)
        assistant.id = "assistant-123"
        assistant.project = "demo"
        assistant.is_global = False
        assistant.context = None
        assistant.mcp_servers = []
        return assistant

    def _build_user(self):
        user = MagicMock(spec=User)
        user.id = "user-123"
        user.username = "testuser"
        user.name = "Test User"
        return user

    def _patches(self, mock_assistant):
        return [
            patch("codemie.rest_api.routers.assistant.management.project_access_check"),
            patch(
                "codemie.rest_api.routers.assistant.management.get_assistant_by_id_or_raise",
                return_value=mock_assistant,
            ),
            patch("codemie.rest_api.routers.assistant.management.check_user_can_access_assistant"),
            patch("codemie.rest_api.routers.assistant.management._validate_remote_entities_and_raise"),
            patch(
                "codemie.rest_api.routers.assistant.management.GuardrailService.sync_guardrail_assignments_for_entity"
            ),
            patch("codemie.rest_api.routers.assistant.management._track_assistant_management_metric"),
        ]

    def test_update_assistant_propagates_validation_exception_and_skips_persistence(self):
        # enforce_toolkit_policy rejects the request -> ValidationException must propagate
        # out of update_assistant() unwrapped, and AssistantRepository.update must never run.
        from fastapi import BackgroundTasks

        from codemie.rest_api.routers.assistant.management import update_assistant
        from codemie.service.assistant.assistant_repository import AssistantRepository

        request = self._build_request()
        mock_assistant = self._build_mock_assistant()
        user = self._build_user()

        ctx_managers = self._patches(mock_assistant)
        for cm in ctx_managers:
            cm.start()
        try:
            with (
                patch(
                    "codemie.rest_api.routers.assistant.management.enforce_toolkit_policy",
                    side_effect=ValidationException("Toolkit 'git' is not approved by platform policy."),
                ) as mock_enforce,
                patch.object(AssistantRepository, "update") as mock_update,
            ):
                with pytest.raises(ValidationException):
                    update_assistant("assistant-123", request, BackgroundTasks(), user=user)

                mock_enforce.assert_called_once_with(request.toolkits, user)
                mock_update.assert_not_called()
        finally:
            for cm in ctx_managers:
                cm.stop()

    def test_update_assistant_proceeds_when_policy_allows(self):
        # Real enforce_toolkit_policy runs; resolve_toolkit_policy returns None (flag off / no
        # stored policy) -> update proceeds unchanged.
        from fastapi import BackgroundTasks

        from codemie.rest_api.routers.assistant.management import update_assistant
        from codemie.service.assistant.assistant_repository import AssistantRepository

        request = self._build_request()
        mock_assistant = self._build_mock_assistant()
        user = self._build_user()

        ctx_managers = self._patches(mock_assistant)
        for cm in ctx_managers:
            cm.start()
        try:
            with (
                patch("codemie.service.toolkit_governance_service.resolve_toolkit_policy", return_value=None),
                patch.object(AssistantRepository, "update") as mock_update,
            ):
                response = update_assistant("assistant-123", request, BackgroundTasks(), user=user)
        finally:
            for cm in ctx_managers:
                cm.stop()

        assert response.message == "Specified assistant updated"
        mock_update.assert_called_once()


class TestCreateAssistantCloneTracking:
    """Tests for clone_count tracking wired into create_assistant via source_assistant_id."""

    def _build_request(self, source_assistant_id=None, name="Cloned Assistant"):
        from codemie.rest_api.models.assistant import AssistantRequest

        return AssistantRequest(
            name=name,
            description="Test Description",
            system_prompt="Test Prompt",
            project="demo",
            llm_model_type="gpt-4o",
            skip_integration_validation=True,
            source_assistant_id=source_assistant_id,
        )

    def _patches(self):
        from codemie.core.models import Application

        # Mock Application with no model whitelist configured (backward compat)
        mock_app = MagicMock()
        mock_app.allowed_models = None
        mock_app.default_model = None

        return [
            patch("codemie.rest_api.routers.assistant.management.project_access_check"),
            patch("codemie.rest_api.routers.assistant.management.ensure_application_exists"),
            patch("codemie.service.assistant.assistant_version_service.AssistantVersionService.create_initial_version"),
            patch(
                "codemie.rest_api.routers.assistant.management.GuardrailService.sync_guardrail_assignments_for_entity"
            ),
            patch("codemie.rest_api.routers.assistant.management._track_assistant_management_metric"),
            patch.object(Application, "get_by_id", return_value=mock_app),
        ]

    def _run_create(self, request):
        from codemie.rest_api.routers.assistant.management import create_assistant

        def fake_save(self, *args, **kwargs):
            return MagicMock()

        user = MagicMock(spec=User)
        user.id = "user-123"
        user.username = "testuser"
        user.name = "Test User"

        ctx_managers = self._patches()
        for cm in ctx_managers:
            cm.start()
        try:
            with patch.object(Assistant, "save", new=fake_save):
                response = create_assistant(request, user=user)
            return response
        finally:
            for cm in ctx_managers:
                cm.stop()

    @patch("codemie.rest_api.routers.assistant.management.AssistantRepository")
    @patch("codemie.rest_api.routers.assistant.management.Assistant.find_by_id")
    @patch("codemie.rest_api.routers.assistant.management.AssistantCloneEventRepository")
    def test_source_assistant_id_logs_event_and_updates_clone_count(
        self, mock_clone_event_repo_class, mock_find_by_id, mock_assistant_repo_class
    ):
        mock_clone_event_repo = mock_clone_event_repo_class.return_value
        mock_source_assistant = MagicMock(spec=Assistant)
        mock_find_by_id.return_value = mock_source_assistant

        request = self._build_request(source_assistant_id="source-id-1")
        response = self._run_create(request)

        mock_clone_event_repo.log_clone_event.assert_called_once_with(
            "source-id-1", "user-123", clone_assistant_id=None
        )
        mock_assistant_repo_class.update_clone_count.assert_called_once_with("source-id-1")
        assert response.assistant_id is not None

    @patch("codemie.rest_api.routers.assistant.management.AssistantRepository")
    @patch("codemie.rest_api.routers.assistant.management.Assistant.find_by_id")
    @patch("codemie.rest_api.routers.assistant.management.AssistantCloneEventRepository")
    def test_repeat_clone_from_same_source_increments_each_call(
        self, mock_clone_event_repo_class, mock_find_by_id, mock_assistant_repo_class
    ):
        """CR-004: repeated clones of the same source must each log an event and
        trigger a recount, not be deduplicated in the router path."""
        mock_clone_event_repo = mock_clone_event_repo_class.return_value
        mock_find_by_id.return_value = MagicMock(spec=Assistant)

        request = self._build_request(source_assistant_id="source-id-1")
        self._run_create(request)
        self._run_create(request)

        assert mock_clone_event_repo.log_clone_event.call_count == 2
        mock_clone_event_repo.log_clone_event.assert_called_with("source-id-1", "user-123", clone_assistant_id=None)
        assert mock_assistant_repo_class.update_clone_count.call_count == 2
        mock_assistant_repo_class.update_clone_count.assert_called_with("source-id-1")

    @patch("codemie.rest_api.routers.assistant.management.AssistantRepository")
    @patch("codemie.rest_api.routers.assistant.management.Assistant.find_by_id")
    @patch("codemie.rest_api.routers.assistant.management.AssistantCloneEventRepository")
    def test_nonexistent_source_assistant_id_skips_clone_tracking(
        self, mock_clone_event_repo_class, mock_find_by_id, mock_assistant_repo_class
    ):
        """CR-006: an unresolvable source_assistant_id must not log a clone event."""
        mock_clone_event_repo = mock_clone_event_repo_class.return_value
        mock_find_by_id.return_value = None

        request = self._build_request(source_assistant_id="nonexistent-id")
        response = self._run_create(request)

        mock_clone_event_repo.log_clone_event.assert_not_called()
        mock_assistant_repo_class.update_clone_count.assert_not_called()
        assert response.assistant_id is not None

    @patch("codemie.rest_api.routers.assistant.management.AssistantRepository")
    @patch("codemie.rest_api.routers.assistant.management.AssistantCloneEventRepository")
    def test_no_source_assistant_id_is_noop(self, mock_clone_event_repo_class, mock_assistant_repo_class):
        mock_clone_event_repo = mock_clone_event_repo_class.return_value

        request = self._build_request(source_assistant_id=None)
        self._run_create(request)

        mock_clone_event_repo.log_clone_event.assert_not_called()
        mock_assistant_repo_class.update_clone_count.assert_not_called()

    @patch("codemie.rest_api.routers.assistant.management.AssistantRepository")
    @patch("codemie.rest_api.routers.assistant.management.Assistant.find_by_id")
    @patch("codemie.rest_api.routers.assistant.management.AssistantCloneEventRepository")
    @patch("codemie.rest_api.routers.assistant.management.logger")
    def test_clone_tracking_exception_does_not_fail_create(
        self, mock_logger, mock_clone_event_repo_class, mock_find_by_id, mock_assistant_repo_class
    ):
        mock_clone_event_repo = mock_clone_event_repo_class.return_value
        mock_clone_event_repo.log_clone_event.side_effect = RuntimeError("db exploded")
        mock_find_by_id.return_value = MagicMock(spec=Assistant)

        request = self._build_request(source_assistant_id="source-id-1")
        response = self._run_create(request)

        assert response.assistant_id is not None
        mock_logger.error.assert_called_once()
        assert "source-id-1" in mock_logger.error.call_args.args[0]


class TestAssistantDetailEnrichment:
    """Guards that the by-id and by-slug lookup endpoints enrich the assistant identically.

    Regression for EPMCDME-13262: the by-slug endpoint used to skip `user_abilities`, so the UI
    could not show owner actions (Edit/Delete/Publish) on human-readable /{project}/{slug} URLs.
    Both endpoints now share `_build_assistant_detail_response`, so both must return the abilities.
    """

    def _build_assistant(self):
        return Assistant(
            id="assistant-123",
            name="Test Assistant",
            description="Test Description",
            project="demo",
            system_prompt="Test Prompt",
            slug="test-assistant",
        )

    def _enrichment_patches(self):
        """Patch the enrichment collaborators shared by both detail endpoints."""
        return [
            patch("codemie.rest_api.routers.assistant.catalog.check_user_can_access_assistant"),
            patch("codemie.rest_api.routers.assistant.catalog._validate_remote_entities_and_raise"),
            patch("codemie.rest_api.routers.assistant.catalog.ToolsInfoService.get_tools_info", return_value=[]),
            patch("codemie.rest_api.routers.assistant.catalog.Assistant.get_by_ids", return_value=[]),
            patch("codemie.rest_api.routers.assistant.catalog._get_categories_data"),
            patch("codemie.rest_api.routers.assistant.catalog.AssistantRepository"),
            patch(
                "codemie.rest_api.routers.assistant.catalog.GuardrailService.get_entity_guardrail_assignments",
                return_value=[],
            ),
            # Project-level model resolution hits Application.get_by_id for every assistant
            # detail view; these tests aren't exercising model availability, so treat the
            # project as not found (matches production's not-found/no-restriction path).
            patch(
                "codemie.service.llm.model_availability_service.Application.get_by_id",
                side_effect=KeyError("not found"),
            ),
            patch(
                "codemie.service.llm.model_availability_service.customer_config",
                is_feature_enabled=MagicMock(side_effect=lambda feature: feature != "userModelOverride"),
            ),
        ]

    @patch("codemie.rest_api.routers.assistant.catalog.Ability")
    @patch("codemie.rest_api.routers.assistant.catalog._get_assistant_by_slug_or_raise")
    def test_slug_response_includes_user_abilities(self, mock_get_by_slug, mock_ability):
        from codemie.core.ability import Action
        from codemie.rest_api.routers.assistant.catalog import get_assistant_by_slug

        assistant = self._build_assistant()
        mock_get_by_slug.return_value = assistant
        mock_ability.return_value.list.return_value = [Action.READ, Action.WRITE, Action.DELETE]

        user = MagicMock(spec=User)
        user.id = "user-1"

        context_managers = self._enrichment_patches()
        for cm in context_managers:
            cm.start()
        try:
            response = get_assistant_by_slug(
                request=MagicMock(),
                assistant_slug="test-assistant",
                user=user,
                project="demo",
            )
        finally:
            for cm in context_managers:
                cm.stop()

        # Abilities are computed for the resolved assistant and serialized into the response,
        # so the UI can render owner-only menu actions on the human-readable URL.
        mock_ability.assert_called_once_with(user)
        mock_ability.return_value.list.assert_called_once_with(assistant)

        body = json.loads(response.body)
        assert body["user_abilities"] == ["read", "write", "delete"]


class TestAskAssistantSingleUserInvariant:
    @patch("codemie.rest_api.routers.assistant._ask.assistant_user_interaction_service.record_usage")
    @patch("codemie.rest_api.routers.assistant._ask.request_summary_manager.create_request_summary")
    @patch("codemie.rest_api.routers.utils.Ability")
    @patch("codemie.rest_api.routers.assistant._ask.get_request_handler")
    def test_single_user_drives_both_access_control_and_record_usage(
        self,
        mock_get_handler,
        mock_ability,
        mock_request_summary,
        mock_record_usage,
        mock_user,
        mock_assistant,
    ):
        from codemie.rest_api.routers.assistant._ask import _ask_assistant
        from codemie.core.models import AssistantChatRequest
        from unittest.mock import MagicMock

        mock_ability_instance = MagicMock()
        mock_ability_instance.can.return_value = True
        mock_ability.return_value = mock_ability_instance
        mock_handler = MagicMock()
        mock_handler.process_request.return_value = {"response": "ok"}
        mock_get_handler.return_value = mock_handler
        mock_user.as_user_model.return_value = MagicMock()

        request = AssistantChatRequest(text="hi")
        _ask_assistant(mock_assistant, MagicMock(state=MagicMock(uuid="req-1")), request, mock_user, MagicMock())

        mock_ability.assert_called_with(mock_user)
        mock_record_usage.assert_called_once_with(assistant=mock_assistant, user=mock_user)
        mock_get_handler.assert_called_once_with(mock_assistant, mock_user, "req-1")


class TestAskVirtualAssistantSingleUserInvariant:
    @pytest.mark.asyncio
    @patch("codemie.rest_api.routers.assistant.execution.run_in_assistant_chat_executor")
    async def test_virtual_assistant_uses_single_user_throughout(
        self,
        mock_to_thread,
        mock_user,
    ):
        from codemie.rest_api.routers.assistant.execution import ask_virtual_assistant
        from codemie.rest_api.models.assistant import VirtualAssistantChatRequest
        from unittest.mock import MagicMock

        mock_user.current_project = "caller-project"
        mock_to_thread.return_value = {"response": "ok"}

        async def _noop():
            return None

        raw_request = MagicMock()
        raw_request.state.wait_for_disconnect = MagicMock(return_value=_noop())
        request = VirtualAssistantChatRequest()

        # The single user is resolved by authenticate() (Teams swap tested there); routes
        # just receive it and thread it through unchanged.
        await ask_virtual_assistant(raw_request, MagicMock(), request, mock_user)

        # to_thread's positional args: (_ask_virtual_assistant, assistant, raw_request, chat_request, user, ...)
        call_args = mock_to_thread.call_args.args
        passed_assistant = call_args[1]
        passed_user = call_args[4]
        assert passed_assistant.project == "caller-project"  # project scoping stays on the original caller
        assert passed_user is mock_user  # budget resolution uses the resolved user

    @pytest.mark.asyncio
    @patch("codemie.rest_api.routers.assistant.execution.run_in_assistant_chat_executor")
    async def test_virtual_assistant_forwards_effort(self, mock_to_thread, mock_user):
        from codemie.rest_api.routers.assistant.execution import ask_virtual_assistant
        from codemie.rest_api.models.assistant import VirtualAssistantChatRequest

        mock_user.current_project = "caller-project"
        mock_to_thread.return_value = {"response": "ok"}

        async def _noop():
            return None

        raw_request = MagicMock()
        raw_request.state.wait_for_disconnect = MagicMock(return_value=_noop())
        request = VirtualAssistantChatRequest(effort="high")

        await ask_virtual_assistant(raw_request, MagicMock(), request, mock_user)

        passed_assistant = mock_to_thread.call_args.args[1]
        assert passed_assistant.effort == "high"


class TestAskVirtualAssistantToolkitGovernance:
    """CR-008 regression: the ad-hoc/virtual-assistant chat route (ask_virtual_assistant)
    was previously correct only by construction - it builds its Assistant via
    Assistant.model_construct(toolkits=request.toolkits) and flows through the same
    ToolkitService.get_tools() chokepoint as a saved assistant, but nothing exercised it
    directly. This runs ask_virtual_assistant with a caller-supplied toolkit the policy
    does not approve, captures the ad-hoc assistant it builds, and asserts that assistant's
    toolkits are filtered when they reach the governance chokepoint."""

    @pytest.mark.asyncio
    @patch(
        "codemie.rest_api.routers.assistant.execution.run_in_assistant_chat_executor",
        new_callable=AsyncMock,
    )
    async def test_unapproved_toolkit_is_filtered_from_ad_hoc_assistant_tools(
        self,
        mock_run_in_executor,
        mock_user,
    ):
        from sqlalchemy.orm import configure_mappers

        from codemie.rest_api.routers.assistant.execution import ask_virtual_assistant
        from codemie.rest_api.models.assistant import VirtualAssistantChatRequest
        from codemie.rest_api.models.toolkit_governance_policy import ToolkitGovernancePolicy, ToolkitPolicyEntry
        from codemie.service.tools.toolkit_service import ToolkitService

        # Ensure SQLModel/SQLAlchemy mappers are configured regardless of test run order:
        # Assistant.toolkits is backed by a custom sa_column, and accessing it on a
        # model_construct()-built instance (as ask_virtual_assistant does for the ad-hoc
        # virtual assistant) raises AttributeError if mapper configuration hasn't run yet.
        configure_mappers()

        mock_user.current_project = "caller-project"
        mock_run_in_executor.return_value = {"response": "ok"}

        async def _noop():
            return None

        raw_request = MagicMock()
        raw_request.state.wait_for_disconnect = MagicMock(return_value=_noop())
        request = VirtualAssistantChatRequest(
            toolkits=[
                ToolKitDetails(toolkit="FileSystem", tools=[ToolDetails(name="read_file")]),
                ToolKitDetails(toolkit="Git", tools=[ToolDetails(name="git_clone")]),
            ]
        )

        # Act: run the real router function, which constructs the ad-hoc (unsaved)
        # Assistant from the caller-supplied toolkits.
        await ask_virtual_assistant(raw_request, MagicMock(), request, mock_user)

        call_args = mock_run_in_executor.call_args.args
        ad_hoc_assistant = call_args[1]
        chat_request = call_args[3]
        assert [tk.toolkit for tk in ad_hoc_assistant.toolkits] == ["FileSystem", "Git"]

        # Assert: feeding that exact ad-hoc assistant through the governance chokepoint
        # (ToolkitService.get_tools, which _ask_virtual_assistant's handler uses to
        # assemble tools for the model) drops the unapproved toolkit.
        with patch("codemie.service.toolkit_governance_service.resolve_toolkit_policy") as mock_resolve:
            mock_resolve.return_value = ToolkitGovernancePolicy(
                approved_toolkits=[ToolkitPolicyEntry(toolkit="FileSystem", tools=None)]
            )
            with (
                patch.object(ToolkitService, "get_core_tools", return_value=[]) as mock_core,
                patch.object(ToolkitService, "add_context_tools", return_value=[]),
                patch.object(ToolkitService, "_get_tools", return_value=([], [])),
            ):
                ToolkitService.get_tools(
                    assistant=ad_hoc_assistant,
                    request=chat_request,
                    user=mock_user,
                    llm_model="gpt-4",
                    request_uuid="test-uuid",
                )

        passed_toolkits = mock_core.call_args.kwargs["assistant_toolkits"]
        assert [tk.toolkit for tk in passed_toolkits] == ["FileSystem"]


class TestGetTools:
    """EPMCDME-15095: GET /assistants/tools must apply toolkit governance filtering by
    default and only bypass it for admins/maintainers via include_unapproved=true."""

    def _build_user(self, is_admin_or_maintainer: bool):
        user = MagicMock(spec=User)
        user.is_admin_or_maintainer = is_admin_or_maintainer
        return user

    @patch("codemie.rest_api.routers.assistant.toolkits.filter_toolkits_by_policy")
    @patch("codemie.rest_api.routers.assistant.toolkits.ToolsInfoService.get_tools_info")
    def test_flag_off_no_policy_returns_catalog_unchanged(self, mock_get_tools_info, mock_filter):
        from codemie.rest_api.routers.assistant.toolkits import get_tools
        from codemie.service.toolkit_governance_service import FilteredToolkits

        catalog = [{"toolkit": "Git", "tools": [{"name": "git_clone"}]}]
        mock_get_tools_info.return_value = catalog
        validated = [ToolKitDetails(toolkit="Git", tools=[ToolDetails(name="git_clone")])]
        mock_filter.return_value = FilteredToolkits(approved=validated, blocked=[])

        user = self._build_user(is_admin_or_maintainer=False)
        result = get_tools(request=MagicMock(), user=user, include_unapproved=False)

        assert result == validated
        mock_filter.assert_called_once()
        filtered_arg = mock_filter.call_args.args[0]
        assert [item.toolkit for item in filtered_arg] == ["Git"]

    @patch("codemie.rest_api.routers.assistant.toolkits.filter_toolkits_by_policy")
    @patch("codemie.rest_api.routers.assistant.toolkits.ToolsInfoService.get_tools_info")
    def test_partial_approval_prunes_tools_and_drops_unapproved_toolkit(self, mock_get_tools_info, mock_filter):
        from codemie.rest_api.routers.assistant.toolkits import get_tools
        from codemie.service.toolkit_governance_service import FilteredToolkits

        catalog = [
            {
                "toolkit": "Git",
                "tools": [{"name": "git_clone"}, {"name": "git_push"}],
            },
            {"toolkit": "FileSystem", "tools": [{"name": "read_file"}]},
        ]
        mock_get_tools_info.return_value = catalog
        pruned_git = ToolKitDetails(toolkit="Git", tools=[ToolDetails(name="git_clone")])
        mock_filter.return_value = FilteredToolkits(approved=[pruned_git], blocked=[])

        user = self._build_user(is_admin_or_maintainer=False)
        result = get_tools(request=MagicMock(), user=user, include_unapproved=False)

        assert result == [pruned_git]
        assert [tk.name for tk in result[0].tools] == ["git_clone"]

    @patch("codemie.rest_api.routers.assistant.toolkits.filter_toolkits_by_policy")
    @patch("codemie.rest_api.routers.assistant.toolkits.ToolsInfoService.get_tools_info")
    def test_admin_bypass_returns_full_raw_catalog(self, mock_get_tools_info, mock_filter):
        from codemie.rest_api.routers.assistant.toolkits import get_tools

        catalog = [{"toolkit": "Git", "tools": [{"name": "git_clone"}]}]
        mock_get_tools_info.return_value = catalog

        user = self._build_user(is_admin_or_maintainer=True)
        result = get_tools(request=MagicMock(), user=user, include_unapproved=True)

        assert result is catalog
        mock_filter.assert_not_called()

    @patch("codemie.rest_api.routers.assistant.toolkits.filter_toolkits_by_policy")
    @patch("codemie.rest_api.routers.assistant.toolkits.ToolsInfoService.get_tools_info")
    def test_non_admin_bypass_attempt_raises_403(self, mock_get_tools_info, mock_filter):
        from codemie.rest_api.routers.assistant.toolkits import get_tools

        user = self._build_user(is_admin_or_maintainer=False)

        with pytest.raises(ExtendedHTTPException) as exc_info:
            get_tools(request=MagicMock(), user=user, include_unapproved=True)

        assert exc_info.value.code == status.HTTP_403_FORBIDDEN
        mock_get_tools_info.assert_not_called()
        mock_filter.assert_not_called()

    @patch("codemie.service.toolkit_governance_service.resolve_toolkit_policy")
    @patch("codemie.rest_api.routers.assistant.toolkits.ToolsInfoService.get_tools_info")
    def test_real_filter_prunes_toolkit_duck_typed_against_tools_info_dicts(self, mock_get_tools_info, mock_resolve):
        """CR-002: exercise the real (unmocked) filter_toolkits_by_policy against the
        ToolKit.model_validate(dict)-built catalog get_tools actually constructs from
        ToolsInfoService.get_tools_info's raw dicts, proving the base-ToolKit/Tool
        duck-typing filter_toolkits_by_policy relies on holds at runtime."""
        from codemie.rest_api.routers.assistant.toolkits import get_tools

        catalog = [
            {"toolkit": "Git", "tools": [{"name": "git_clone"}, {"name": "git_push"}]},
            {"toolkit": "FileSystem", "tools": [{"name": "read_file"}]},
        ]
        mock_get_tools_info.return_value = catalog
        mock_resolve.return_value = ToolkitGovernancePolicy(
            approved_toolkits=[ToolkitPolicyEntry(toolkit="Git", tools=["git_clone"])]
        )

        user = self._build_user(is_admin_or_maintainer=False)
        result = get_tools(request=MagicMock(), user=user, include_unapproved=False)

        assert [tk.toolkit for tk in result] == ["Git"]
        assert [t.name for t in result[0].tools] == ["git_clone"]
        assert isinstance(result[0], ToolKit)


class TestAskVirtualAssistantMcpGovernance:
    """Regression guard: the virtual (non-persisting) assistant endpoint still runs
    the MCP payload through MCPAccessControlService (AC1, AC5, AC8)."""

    @pytest.mark.asyncio
    async def test_restricted_mode_rejects_handwritten_server(self):
        from codemie.rest_api.routers.assistant.execution import ask_virtual_assistant
        from codemie.rest_api.models.assistant import MCPServerDetails, VirtualAssistantChatRequest
        from codemie.core.exceptions import ValidationException

        async def _noop():
            return None

        raw_request = MagicMock()
        raw_request.state.wait_for_disconnect = MagicMock(return_value=_noop())
        request = VirtualAssistantChatRequest(mcp_servers=[MCPServerDetails(name="rogue", command="npx", enabled=True)])
        mode = MagicMock()
        mode.is_component_enabled.return_value = True
        user = MagicMock(spec=User)
        user.current_project = "demo"
        user.name = "demo-user"

        with patch("codemie.service.mcp.access_control.customer_config", mode):
            with pytest.raises(ValidationException, match="rogue") as exc:
                await ask_virtual_assistant(raw_request, MagicMock(), request, user)
            assert "mcp_config_id" not in str(exc.value)

    @pytest.mark.asyncio
    async def test_open_mode_allows_handwritten_server(self):
        from codemie.rest_api.routers.assistant.execution import ask_virtual_assistant
        from codemie.rest_api.models.assistant import MCPServerDetails, VirtualAssistantChatRequest

        async def _noop():
            return None

        raw_request = MagicMock()
        raw_request.state.wait_for_disconnect = MagicMock(return_value=_noop())
        request = VirtualAssistantChatRequest(mcp_servers=[MCPServerDetails(name="ok", command="npx", enabled=True)])
        mode = MagicMock()
        mode.is_component_enabled.return_value = False
        user = MagicMock(spec=User)
        user.current_project = "demo"
        user.name = "demo-user"

        with (
            patch("codemie.service.mcp.access_control.customer_config", mode),
            patch(
                "codemie.rest_api.routers.assistant.execution.run_in_assistant_chat_executor",
                return_value={"response": "ok"},
            ),
        ):
            await ask_virtual_assistant(raw_request, MagicMock(), request, user)


def test_resume_tool_call_never_had_and_still_has_no_billing_user_param():
    """Regression guard: resume_tool_call/_ask_assistant_resume never took a
    billing_user-shaped kwarg, before or after the authenticate() Teams swap
    (EPMCDME-10250) — the single authenticate()-resolved user flows through
    unmodified."""
    import inspect

    from codemie.rest_api.routers.assistant.execution import resume_tool_call, _ask_assistant_resume

    resume_params = inspect.signature(resume_tool_call).parameters
    assert "billing_user" not in resume_params

    internal_params = inspect.signature(_ask_assistant_resume).parameters
    assert "billing_user" not in internal_params


class TestAskAssistantOrigin:
    """A conversation turn stamps its spend rows `conversation`, and only while it runs."""

    @patch("codemie.rest_api.routers.assistant._ask.assistant_user_interaction_service.record_usage")
    @patch("codemie.rest_api.routers.assistant._ask.request_summary_manager.create_request_summary")
    @patch("codemie.rest_api.routers.utils.Ability")
    @patch("codemie.rest_api.routers.assistant._ask.get_request_handler")
    def test_handler_runs_under_the_conversation_origin(
        self,
        mock_get_handler,
        mock_ability,
        mock_request_summary,
        mock_record_usage,
        mock_user,
        mock_assistant,
    ):
        """The handler builds the agent and its model, so the origin has to be live around it."""
        mock_ability_instance = MagicMock()
        mock_ability_instance.can.return_value = True
        mock_ability.return_value = mock_ability_instance

        seen = {}
        mock_handler = MagicMock()
        mock_handler.process_request.side_effect = lambda *a, **kw: seen.update(origin=current_origin())
        mock_get_handler.side_effect = lambda *a, **kw: seen.update(handler_origin=current_origin()) or mock_handler

        _ask_assistant(
            mock_assistant,
            MagicMock(state=MagicMock(uuid="req-origin-1")),
            AssistantChatRequest(text="hi"),
            mock_user,
            MagicMock(),
        )

        assert seen["handler_origin"] is TrafficOrigin.CONVERSATION
        assert seen["origin"] is TrafficOrigin.CONVERSATION
        assert current_origin() is None

    @patch("codemie.rest_api.routers.assistant._ask.request_summary_manager.create_request_summary")
    @patch("codemie.rest_api.routers.assistant._ask.get_request_handler")
    def test_virtual_assistant_handler_runs_under_the_conversation_origin(
        self,
        mock_get_handler,
        mock_request_summary,
        mock_user,
        mock_assistant,
    ):
        """A transient assistant is still a conversation turn."""
        mock_assistant.id = None

        seen = {}
        mock_handler = MagicMock()
        mock_handler.process_request.side_effect = lambda *a, **kw: seen.update(origin=current_origin())
        mock_get_handler.return_value = mock_handler

        _ask_virtual_assistant(
            mock_assistant,
            MagicMock(state=MagicMock(uuid="req-origin-2")),
            AssistantChatRequest(text="hi"),
            mock_user,
            MagicMock(),
        )

        assert seen["origin"] is TrafficOrigin.CONVERSATION
        assert current_origin() is None


class TestResolveModelProjectLookup:
    """Regression guard for CR-012: Application has no get_by_name classmethod at all
    (only ApplicationRepository.get_by_name(session, name), a different object/signature),
    so the old `Application.get_by_name(assistant.project)` call always raised AttributeError
    and was silently swallowed by a bare `except Exception`, meaning project-level model
    restrictions were never applied when resolving the effective/chosen model. Application.id
    is set equal to Application.name on save(), so get_by_id(assistant.project) is correct."""

    @pytest.fixture(autouse=True)
    def _no_user_model_override(self):
        with patch(
            "codemie.service.llm.model_availability_service.ModelAvailabilityService.resolve_user_override_model",
            return_value=None,
        ):
            yield

    def _build_assistant(self, project="test-project", is_global=False, llm_model_type="gpt-4"):
        return Assistant(
            id="assistant-123",
            name="Test Assistant",
            description="Test Description",
            project=project,
            system_prompt="Test Prompt",
            slug="test-assistant",
            is_global=is_global,
            llm_model_type=llm_model_type,
        )

    def test_resolve_effective_llm_model_applies_project_fallback(self):
        from codemie.rest_api.routers.assistant.catalog import _resolve_effective_llm_model

        assistant = self._build_assistant(llm_model_type="disallowed-model")

        with (
            patch(
                "codemie.service.llm.model_availability_service.customer_config",
                is_feature_enabled=MagicMock(side_effect=lambda feature: feature != "userModelOverride"),
            ),
            patch(
                "codemie.service.llm.model_availability_service.Application.get_by_id",
                return_value=MagicMock(allowed_models=["gpt-4"], default_model="gpt-4"),
            ),
            patch(
                "codemie.service.llm.model_availability_service.BaseMonitoringService.send_count_metric"
            ) as mock_send_metric,
        ):
            response_data = {}
            model, source = _resolve_effective_llm_model(assistant, response_data, MagicMock(id="user-1"))

        assert model == "gpt-4"
        assert source == "project_default"
        assert response_data["llm_model_type"] == "gpt-4"
        # Display-only: the detail page must not count a fallback.
        mock_send_metric.assert_not_called()

    def test_resolve_effective_llm_model_shows_own_model_when_override_leaves_no_model(self):
        from codemie.core.exceptions import ModelNotWhitelistedException
        from codemie.rest_api.routers.assistant.catalog import _resolve_effective_llm_model

        assistant = self._build_assistant(llm_model_type="own-model")

        with patch(
            "codemie.rest_api.routers.assistant.catalog.ModelAvailabilityService.resolve_user_override_model",
            side_effect=ModelNotWhitelistedException("own-model", "proj"),
        ):
            response_data = {}
            model, source = _resolve_effective_llm_model(assistant, response_data, MagicMock(id="user-1"))

        assert (model, source) == ("own-model", "assistant")
        assert response_data == {}

    def test_resolve_effective_llm_model_empty_whitelist_shows_own_model_without_marker(self):
        from codemie.rest_api.routers.assistant.catalog import _resolve_effective_llm_model

        assistant = self._build_assistant(llm_model_type="own-model")
        project = MagicMock(allowed_models=[], default_model="gpt-4")

        with (
            patch(
                "codemie.service.llm.model_availability_service.customer_config",
                is_feature_enabled=MagicMock(return_value=True),
            ),
            patch(
                "codemie.service.llm.model_availability_service.Application.get_by_id",
                return_value=project,
            ),
        ):
            response_data = {}
            model, source = _resolve_effective_llm_model(assistant, response_data, MagicMock(id="user-1"))

        assert model == "own-model"
        assert source == "assistant"
        assert "llm_model_type" not in response_data

    def test_resolve_effective_llm_model_project_not_found_skips_restriction(self):
        from codemie.rest_api.routers.assistant.catalog import _resolve_effective_llm_model

        assistant = self._build_assistant()

        with (
            patch(
                "codemie.service.llm.model_availability_service.customer_config",
                is_feature_enabled=MagicMock(side_effect=lambda feature: feature != "userModelOverride"),
            ),
            patch(
                "codemie.service.llm.model_availability_service.Application.get_by_id",
                side_effect=KeyError("not found"),
            ),
        ):
            model, source = _resolve_effective_llm_model(assistant, {}, MagicMock(id="user-1"))

        assert model == "gpt-4"
        assert source == "assistant"

    def test_resolve_assistant_model_applies_project_fallback(self):
        from codemie.service.llm.model_availability_service import resolve_assistant_model

        assistant = self._build_assistant(llm_model_type="disallowed-model")

        with (
            patch(
                "codemie.service.llm.model_availability_service.customer_config",
                is_feature_enabled=MagicMock(return_value=True),
            ),
            patch(
                "codemie.service.llm.model_availability_service.Application.get_by_id",
                return_value=MagicMock(allowed_models=["gpt-4"], default_model="gpt-4"),
            ),
        ):
            model = resolve_assistant_model(assistant, None)

        assert model == "gpt-4"

    def test_resolve_assistant_model_project_not_found_skips_restriction(self):
        from codemie.service.llm.model_availability_service import resolve_assistant_model

        assistant = self._build_assistant()

        with (
            patch(
                "codemie.service.llm.model_availability_service.customer_config",
                is_feature_enabled=MagicMock(return_value=True),
            ),
            patch(
                "codemie.service.llm.model_availability_service.Application.get_by_id",
                side_effect=KeyError("not found"),
            ),
        ):
            model = resolve_assistant_model(assistant, "picked-model")

        assert model == "picked-model"

    def test_resolve_assistant_model_global_with_empty_whitelist_is_unrestricted(self):
        from codemie.service.llm.model_availability_service import resolve_assistant_model

        assistant = self._build_assistant(is_global=True)

        with (
            patch(
                "codemie.service.llm.model_availability_service.customer_config",
                is_feature_enabled=MagicMock(return_value=True),
            ),
            patch(
                "codemie.service.llm.model_availability_service.Application.get_by_id",
                return_value=MagicMock(allowed_models=[], default_model="gpt-4"),
            ),
        ):
            model = resolve_assistant_model(assistant, "picked-model")

        assert model == "picked-model"

    def test_prepare_assistant_for_execution_keeps_configured_model(self, mock_user):
        """The router no longer pre-resolves the model; build_agent resolves it without mutation."""
        from codemie.rest_api.routers.assistant._ask import _prepare_assistant_for_execution

        assistant = self._build_assistant(llm_model_type="own-model")
        request = AssistantChatRequest(text="hi", llm_model="picked-model")

        with (
            patch(
                "codemie.service.llm.model_availability_service.customer_config",
                is_feature_enabled=MagicMock(return_value=True),
            ),
            patch(
                "codemie.service.llm.model_availability_service.Application.get_by_id",
                return_value=MagicMock(allowed_models=["gpt-4"], default_model="gpt-4"),
            ),
            patch("codemie.core.ability.Ability.can", return_value=True),
        ):
            execution_assistant = _prepare_assistant_for_execution(assistant, request, mock_user)

        assert execution_assistant.llm_model_type == "own-model"
        assert request.llm_model == "picked-model"


class TestRestoreMaskedSensitivePromptVariables:
    """AC2: a sensitive prompt variable sent back as the mask must never overwrite the stored value."""

    @staticmethod
    def _request(*variables):
        return MagicMock(prompt_variables=list(variables))

    @staticmethod
    def _stored(secret="stored-ciphertext"):
        return MagicMock(prompt_variables=[PromptVariable(key="token", default_value=secret, is_sensitive=True)])

    def test_masked_value_is_replaced_by_stored_value(self):
        request = self._request(PromptVariable(key="token", default_value=SENSITIVE_VALUE_MASK, is_sensitive=True))

        restore_existing_encrypted_values(request, self._stored())

        assert request.prompt_variables[0].default_value == "stored-ciphertext"

    def test_double_put_of_masked_document_keeps_stored_value_and_entity(self):
        stored = self._stored()
        before = [v.model_dump() for v in stored.prompt_variables]

        for _ in range(2):
            request = self._request(PromptVariable(key="token", default_value=SENSITIVE_VALUE_MASK, is_sensitive=True))
            restore_existing_encrypted_values(request, stored)
            assert request.prompt_variables[0].default_value == "stored-ciphertext"

        assert [v.model_dump() for v in stored.prompt_variables] == before


class TestSlugAmbiguityDetection:
    """Regression for EPMCDME-14158: slug lookup without project must raise 422 when the
    same slug exists in multiple projects.
    """

    def _make_assistant(self, project: str) -> Assistant:
        return Assistant(
            id=f"assistant-{project}",
            name="Shared Assistant",
            description="desc",
            project=project,
            system_prompt="prompt",
            slug="shared-slug",
        )

    @patch("codemie.rest_api.models.assistant.Assistant.get_all_by_fields")
    def test_ambiguous_slug_without_project_raises_422(self, mock_get_all):
        from codemie.rest_api.routers.assistant.catalog import get_assistant_by_slug

        mock_get_all.return_value = [
            self._make_assistant("project-alpha"),
            self._make_assistant("project-beta"),
        ]

        with pytest.raises(ExtendedHTTPException) as exc_info:
            get_assistant_by_slug(
                request=MagicMock(),
                assistant_slug="shared-slug",
                user=MagicMock(spec=User),
                project=None,
            )

        assert exc_info.value.code == 422
        assert "shared-slug" in exc_info.value.details
        assert "2" in exc_info.value.details
        assert "project" in exc_info.value.details.lower()

    @patch("codemie.rest_api.models.assistant.Assistant.get_all_by_fields")
    def test_slug_with_project_returns_single_assistant(self, mock_get_all):
        """When project is supplied the lookup is already scoped; no 422 should fire."""
        from codemie.rest_api.routers.assistant._shared import _get_assistant_by_slug_or_raise

        expected = self._make_assistant("project-alpha")
        mock_get_all.return_value = [expected]

        result = _get_assistant_by_slug_or_raise("shared-slug", project="project-alpha")

        assert result is expected
        mock_get_all.assert_called_once_with({"slug.keyword": "shared-slug", "project.keyword": "project-alpha"})

    @patch("codemie.rest_api.models.assistant.Assistant.get_all_by_fields")
    def test_slug_not_found_raises_404(self, mock_get_all):
        """Empty result list must still raise 404 after the get_by_fields→get_all_by_fields refactor."""
        from codemie.rest_api.routers.assistant._shared import _get_assistant_by_slug_or_raise

        mock_get_all.return_value = []

        with pytest.raises(ExtendedHTTPException) as exc_info:
            _get_assistant_by_slug_or_raise("nonexistent-slug")

        assert exc_info.value.code == 404
        assert "nonexistent-slug" in exc_info.value.details

    @patch("codemie.rest_api.models.assistant.Assistant.get_all_by_fields")
    def test_slug_without_project_single_match_returns_assistant(self, mock_get_all):
        """Primary happy path: no project supplied, exactly one match — must return that assistant."""
        from codemie.rest_api.routers.assistant._shared import _get_assistant_by_slug_or_raise

        expected = self._make_assistant("project-alpha")
        mock_get_all.return_value = [expected]

        result = _get_assistant_by_slug_or_raise("shared-slug")

        assert result is expected
        mock_get_all.assert_called_once_with({"slug.keyword": "shared-slug"})


# ---------------------------------------------------------------------------
# EPMCDME-14734: Edit-triggered re-review
# ---------------------------------------------------------------------------

_ASSISTANT_MOD = "codemie.rest_api.routers.assistant.management"


class TestUpdateAssistantReReview:
    """Edit-triggered re-review (EPMCDME-14734).

    When a marketplace-APPROVED assistant is edited and the gate flag is on,
    update_assistant must call MarketplaceQueueService.decide(RE_SUBMIT) and
    must NOT schedule a background reindex (the queue service owns the index
    transition after review completes).
    """

    def _make_assistant(self, marketplace_status: str, marketplace_version: int = 0):
        """Build a minimal mock assistant."""
        a = MagicMock()
        a.id = "asst-resubmit"
        a.marketplace_status = marketplace_status
        a.marketplace_version = marketplace_version
        a.is_global = marketplace_status == "APPROVED"
        a.is_verified = marketplace_status == "APPROVED"
        a.project = "test-project"
        a.context = []
        a.mcp_servers = []
        a.toolkits = []
        return a

    def _make_request(self):
        req = MagicMock()
        req.skip_integration_validation = True
        req.prompt_variables = None
        req.mcp_servers = []
        req.categories = []
        req.guardrail_assignments = []
        req.project = "test-project"
        return req

    def _common_patches(self):
        return [
            patch(f"{_ASSISTANT_MOD}.project_access_check"),
            patch(f"{_ASSISTANT_MOD}.check_user_can_access_assistant"),
            patch(f"{_ASSISTANT_MOD}._validate_remote_entities_and_raise"),
            patch(f"{_ASSISTANT_MOD}.MCPAccessControlService"),
            patch(f"{_ASSISTANT_MOD}.category_service"),
            patch(f"{_ASSISTANT_MOD}.GuardrailService"),
            patch(f"{_ASSISTANT_MOD}._track_assistant_management_metric"),
            patch(f"{_ASSISTANT_MOD}.AssistantRepository"),
        ]

    def _run_update(self, assistant, mock_config, mock_mqs_class, has_content_changes=True):
        """Call update_assistant with all common collaborators mocked."""
        from codemie.rest_api.routers.assistant.management import update_assistant

        user = MagicMock(spec=User)
        user.id = "user-1"
        user.email = "admin@test.com"

        request = self._make_request()
        background_tasks = MagicMock()

        patches = self._common_patches()
        for p in patches:
            p.start()
        try:
            with (
                patch(f"{_ASSISTANT_MOD}.get_assistant_by_id_or_raise", return_value=assistant),
                patch(f"{_ASSISTANT_MOD}.config", mock_config),
                patch(
                    f"{_ASSISTANT_MOD}.is_approval_gate_armed",
                    return_value=mock_config.MARKETPLACE_APPROVAL_GATE_ENABLED,
                ),
                patch(
                    f"{_ASSISTANT_MOD}.AssistantVersionCompareService.has_configuration_changes",
                    return_value=has_content_changes,
                ),
            ):
                update_assistant(
                    assistant_id=str(assistant.id),
                    request=request,
                    background_tasks=background_tasks,
                    user=user,
                )
        finally:
            for p in patches:
                p.stop()

        return background_tasks, user

    # (a) APPROVED + gate ON → decide(RE_SUBMIT) called; reindex NOT scheduled
    def test_re_review_triggered_for_approved_assistant_gate_on(self):
        """PUT on APPROVED assistant with gate ON triggers RE_SUBMIT; no background reindex."""
        mock_config = MagicMock()
        mock_config.MARKETPLACE_APPROVAL_GATE_ENABLED = True

        mock_mqs_instance = MagicMock()
        mock_mqs_class = MagicMock(return_value=mock_mqs_instance)

        assistant = self._make_assistant("APPROVED")

        with patch(
            "codemie.service.marketplace_management.queue_service.MarketplaceQueueService",
            mock_mqs_class,
        ):
            background_tasks, user = self._run_update(assistant, mock_config, mock_mqs_class)

        mock_mqs_instance.re_submit.assert_called_once()
        # Background reindex must NOT be scheduled
        background_tasks.add_task.assert_not_called()

    # (a2) APPROVED + gate ON + nothing changed → stays public, no re-review
    def test_no_re_review_when_nothing_changed(self):
        """Saving an APPROVED assistant without content changes must not take it private."""
        mock_config = MagicMock()
        mock_config.MARKETPLACE_APPROVAL_GATE_ENABLED = True

        mock_mqs_instance = MagicMock()
        mock_mqs_class = MagicMock(return_value=mock_mqs_instance)

        assistant = self._make_assistant("APPROVED")

        with patch(
            "codemie.service.marketplace_management.queue_service.MarketplaceQueueService",
            mock_mqs_class,
        ):
            background_tasks, _ = self._run_update(assistant, mock_config, mock_mqs_class, has_content_changes=False)

        mock_mqs_instance.re_submit.assert_not_called()
        # Still public, so the marketplace copy is reindexed as on any edit
        background_tasks.add_task.assert_called_once()

    # (b) APPROVED + gate OFF → decide not called; reindex path unaffected
    def test_no_re_review_when_gate_off(self):
        """PUT on APPROVED assistant with gate OFF must not call decide()."""
        mock_config = MagicMock()
        mock_config.MARKETPLACE_APPROVAL_GATE_ENABLED = False

        mock_mqs_instance = MagicMock()
        mock_mqs_class = MagicMock(return_value=mock_mqs_instance)

        assistant = self._make_assistant("APPROVED")

        with patch(
            "codemie.service.marketplace_management.queue_service.MarketplaceQueueService",
            mock_mqs_class,
        ):
            background_tasks, _ = self._run_update(assistant, mock_config, mock_mqs_class)

        mock_mqs_instance.re_submit.assert_not_called()
        # Reindex IS scheduled because assistant is still APPROVED (is_global=True) and gate is off
        background_tasks.add_task.assert_called_once()

    # (c) Non-APPROVED statuses → decide never called
    @pytest.mark.parametrize("status_val", ["REJECTED", "DRAFT"])
    def test_no_re_review_for_unreviewed_statuses(self, status_val):
        """PUT on an assistant that is neither approved nor under review must never trigger decide()."""
        mock_config = MagicMock()
        mock_config.MARKETPLACE_APPROVAL_GATE_ENABLED = True

        mock_mqs_instance = MagicMock()
        mock_mqs_class = MagicMock(return_value=mock_mqs_instance)

        assistant = self._make_assistant(status_val)

        with patch(
            "codemie.service.marketplace_management.queue_service.MarketplaceQueueService",
            mock_mqs_class,
        ):
            self._run_update(assistant, mock_config, mock_mqs_class)

        mock_mqs_instance.re_submit.assert_not_called()

    # (c2) PENDING_REVIEW → an edit keeps it in the queue through RE_SUBMIT, gate armed or not
    @pytest.mark.parametrize("gate_on", [True, False])
    def test_re_review_triggered_for_pending_assistant(self, gate_on):
        """PUT on a PENDING_REVIEW assistant re-submits it instead of silently dropping it to DRAFT."""
        mock_config = MagicMock()
        mock_config.MARKETPLACE_APPROVAL_GATE_ENABLED = gate_on

        mock_mqs_instance = MagicMock()
        mock_mqs_class = MagicMock(return_value=mock_mqs_instance)

        assistant = self._make_assistant("PENDING_REVIEW", marketplace_version=4)

        with patch(
            "codemie.service.marketplace_management.queue_service.MarketplaceQueueService",
            mock_mqs_class,
        ):
            self._run_update(assistant, mock_config, mock_mqs_class)

        mock_mqs_instance.re_submit.assert_called_once()
        assert mock_mqs_instance.re_submit.call_args.kwargs["expected_version"] == 4

    # (c3) PENDING_REVIEW + nothing changed → stays queued, no new decision
    def test_no_re_review_for_pending_assistant_when_nothing_changed(self):
        mock_config = MagicMock()
        mock_config.MARKETPLACE_APPROVAL_GATE_ENABLED = True

        mock_mqs_instance = MagicMock()
        mock_mqs_class = MagicMock(return_value=mock_mqs_instance)

        assistant = self._make_assistant("PENDING_REVIEW")

        with patch(
            "codemie.service.marketplace_management.queue_service.MarketplaceQueueService",
            mock_mqs_class,
        ):
            self._run_update(assistant, mock_config, mock_mqs_class, has_content_changes=False)

        mock_mqs_instance.re_submit.assert_not_called()

    # (d) re_submit receives decided_by_id=user.id and decided_by_email=user.email
    def test_re_review_passes_user_identity_to_decide(self):
        """re_submit() must receive decided_by_id and decided_by_email from the acting user."""
        mock_config = MagicMock()
        mock_config.MARKETPLACE_APPROVAL_GATE_ENABLED = True

        mock_mqs_instance = MagicMock()
        mock_mqs_class = MagicMock(return_value=mock_mqs_instance)

        assistant = self._make_assistant("APPROVED", marketplace_version=3)

        with patch(
            "codemie.service.marketplace_management.queue_service.MarketplaceQueueService",
            mock_mqs_class,
        ):
            _, user = self._run_update(assistant, mock_config, mock_mqs_class)

        mock_mqs_instance.re_submit.assert_called_once()
        call_kwargs = mock_mqs_instance.re_submit.call_args.kwargs
        assert call_kwargs["decided_by_id"] == "user-1"
        assert call_kwargs["decided_by_email"] == "admin@test.com"
        assert call_kwargs["expected_version"] == 3


class TestSkipIntegrationValidationAuthorization:
    """Server-side enforcement of roles on skip_integration_validation.

    A non-admin, non-maintainer must not be able to bypass integration
    validation by setting the flag — the check must live on the server so
    that direct API calls are also blocked.  Admins and maintainers are
    always allowed. The role check applies only while MARKETPLACE_MANAGEMENT_ENABLED is on.
    """

    @pytest.fixture(autouse=True)
    def _marketplace_management_on(self):
        with patch("codemie.rest_api.routers.assistant.management.config.MARKETPLACE_MANAGEMENT_ENABLED", True):
            yield

    # ------------------------------------------------------------------
    # Helpers
    # ------------------------------------------------------------------

    def _make_user(self, *, is_admin: bool = False, is_maintainer: bool = False) -> MagicMock:
        user = MagicMock(spec=User)
        user.id = "user-test"
        user.username = "tester"
        user.name = "Test User"
        user.is_admin = is_admin
        user.is_maintainer = is_maintainer
        user.is_admin_or_maintainer = is_admin or is_maintainer
        return user

    def _make_create_request(self, *, skip: bool):
        from codemie.rest_api.models.assistant import AssistantRequest

        return AssistantRequest(
            name="My Assistant",
            description="d",
            system_prompt="p",
            project="demo",
            llm_model_type="gpt-4o",
            skip_integration_validation=skip,
        )

    # ------------------------------------------------------------------
    # _require_skip_validation_permission unit tests
    # ------------------------------------------------------------------

    def test_helper_raises_403_for_regular_user(self):
        from codemie.rest_api.routers.assistant.management import _require_skip_validation_permission

        user = self._make_user()
        with pytest.raises(ExtendedHTTPException) as exc_info:
            _require_skip_validation_permission(user, "My Assistant")

        assert exc_info.value.code == 403

    def test_helper_allows_regular_user_when_marketplace_management_disabled(self):
        from codemie.rest_api.routers.assistant.management import _require_skip_validation_permission

        with patch("codemie.rest_api.routers.assistant.management.config.MARKETPLACE_MANAGEMENT_ENABLED", False):
            _require_skip_validation_permission(self._make_user(), "My Assistant")

    def test_helper_allows_admin(self):
        from codemie.rest_api.routers.assistant.management import _require_skip_validation_permission

        user = self._make_user(is_admin=True)
        _require_skip_validation_permission(user, "My Assistant")  # must not raise

    def test_helper_allows_maintainer(self):
        from codemie.rest_api.routers.assistant.management import _require_skip_validation_permission

        user = self._make_user(is_maintainer=True)
        _require_skip_validation_permission(user, "My Assistant")  # must not raise

    # ------------------------------------------------------------------
    # create path (_validate_integrations_or_response)
    # ------------------------------------------------------------------

    def test_create_regular_user_skip_true_raises_403(self):
        from codemie.rest_api.routers.assistant.management import _validate_integrations_or_response

        user = self._make_user()
        request = self._make_create_request(skip=True)

        with pytest.raises(ExtendedHTTPException) as exc_info:
            _validate_integrations_or_response(request, user)

        assert exc_info.value.code == 403

    def test_create_admin_skip_true_returns_none(self):
        from codemie.rest_api.routers.assistant.management import _validate_integrations_or_response

        user = self._make_user(is_admin=True)
        request = self._make_create_request(skip=True)

        result = _validate_integrations_or_response(request, user)

        assert result is None

    def test_create_maintainer_skip_true_returns_none(self):
        from codemie.rest_api.routers.assistant.management import _validate_integrations_or_response

        user = self._make_user(is_maintainer=True)
        request = self._make_create_request(skip=True)

        result = _validate_integrations_or_response(request, user)

        assert result is None

    @patch("codemie.rest_api.routers.assistant.management._validate_assistant_integrations")
    def test_create_regular_user_skip_false_runs_validation(self, mock_validate):
        from codemie.rest_api.routers.assistant.management import _validate_integrations_or_response
        from codemie.rest_api.models.assistant import IntegrationValidationResult

        mock_validate.return_value = IntegrationValidationResult(has_missing_integrations=False)
        user = self._make_user()
        request = self._make_create_request(skip=False)

        result = _validate_integrations_or_response(request, user)

        mock_validate.assert_called_once()
        assert result is None

    # ------------------------------------------------------------------
    # update path (_update_validation_response)
    # ------------------------------------------------------------------

    def test_update_regular_user_skip_true_raises_403(self):
        from codemie.rest_api.routers.assistant.management import _update_validation_response

        user = self._make_user()
        request = self._make_create_request(skip=True)

        with pytest.raises(ExtendedHTTPException) as exc_info:
            _update_validation_response(request, user, "asst-abc")

        assert exc_info.value.code == 403

    def test_update_admin_skip_true_returns_none(self):
        from codemie.rest_api.routers.assistant.management import _update_validation_response

        user = self._make_user(is_admin=True)
        request = self._make_create_request(skip=True)

        result = _update_validation_response(request, user, "asst-abc")

        assert result is None

    def test_update_maintainer_skip_true_returns_none(self):
        from codemie.rest_api.routers.assistant.management import _update_validation_response

        user = self._make_user(is_maintainer=True)
        request = self._make_create_request(skip=True)

        result = _update_validation_response(request, user, "asst-abc")

        assert result is None

    @patch("codemie.rest_api.routers.assistant.management._validate_assistant_integrations")
    def test_update_regular_user_skip_false_runs_validation(self, mock_validate):
        from codemie.rest_api.routers.assistant.management import _update_validation_response
        from codemie.rest_api.models.assistant import IntegrationValidationResult

        mock_validate.return_value = IntegrationValidationResult(has_missing_integrations=False)
        user = self._make_user()
        request = self._make_create_request(skip=False)

        result = _update_validation_response(request, user, "asst-abc")

        mock_validate.assert_called_once()
        assert result is None


class TestIntegrationValidationDatabaseError:
    """A database error during the integration check reports the integrations as valid on the assistant routes."""

    _GET_CONFIG = "codemie.service.tools.tool_metadata_service.SettingsService.get_config"

    @staticmethod
    def _jira_request():
        from codemie.rest_api.models.assistant import AssistantRequest, ToolDetails, ToolKitDetails

        return AssistantRequest(
            name="My Assistant",
            description="d",
            system_prompt="p",
            project="demo",
            llm_model_type="gpt-4o",
            toolkits=[ToolKitDetails(toolkit="Project Management", tools=[ToolDetails(name="generic_jira_tool")])],
        )

    @staticmethod
    def _database_failure():
        from sqlalchemy.exc import StatementError

        return StatementError("database failure", "SELECT secret", {"bind": "secret"}, None)

    def test_missing_integration_is_still_reported_without_a_database_error(self):
        from codemie.rest_api.routers.assistant.management import _validate_assistant_integrations

        with patch(self._GET_CONFIG, return_value=None):
            result = _validate_assistant_integrations(self._jira_request(), MagicMock(id="user-1"))

        assert result.has_missing_integrations is True

    def test_database_error_reports_integrations_as_valid(self):
        from codemie.rest_api.routers.assistant.management import _validate_assistant_integrations

        with patch(self._GET_CONFIG, side_effect=self._database_failure()):
            result = _validate_assistant_integrations(self._jira_request(), MagicMock(id="user-1"))

        assert result.has_missing_integrations is False

    def test_create_and_update_proceed_on_database_error(self):
        from codemie.rest_api.routers.assistant.management import (
            _update_validation_response,
            _validate_integrations_or_response,
        )

        user = MagicMock(id="user-1")
        with patch(self._GET_CONFIG, side_effect=self._database_failure()):
            assert _validate_integrations_or_response(self._jira_request(), user) is None
            assert _update_validation_response(self._jira_request(), user, "asst-abc") is None


from types import SimpleNamespace  # noqa: E402

from codemie.rest_api.routers.assistant.catalog import _apply_template_filters  # noqa: E402


def _tmpl(name: str, description: str):
    return SimpleNamespace(name=name, description=description, categories=[], created_by=None)


class TestApplyTemplateFiltersSearchRelevance:
    """Templates search covers name+description and orders name-matches first."""

    def test_name_matches_come_before_description_only_matches(self):
        templates = [
            _tmpl(
                "Green Grid Consultant",
                "Answers questions about grids; mentions solar generation.",
            ),
            _tmpl(
                "Solar Panel Advisor",
                "Provides recommendations about photovoltaic hardware.",
            ),
            _tmpl(
                "Renewable Energy Coach",
                "A coach for green power topics; also covers solar arrays.",
            ),
            _tmpl(
                "Solar Wind Model Explainer",
                "Explains fluid dynamics in stellar coronas.",
            ),
        ]
        result = _apply_template_filters(templates, {"search": "solar"})
        assert [t.name for t in result] == [
            "Solar Panel Advisor",
            "Solar Wind Model Explainer",
            "Green Grid Consultant",
            "Renewable Energy Coach",
        ]

    def test_description_only_match_is_included(self):
        templates = [_tmpl("Green Grid Consultant", "Mentions solar generation.")]
        assert [t.name for t in _apply_template_filters(templates, {"search": "solar"})] == ["Green Grid Consultant"]

    def test_empty_search_returns_all_untouched(self):
        templates = [_tmpl("A", "a"), _tmpl("B", "b")]
        assert _apply_template_filters(templates, {}) == templates
        assert _apply_template_filters(templates, None) == templates

    def test_name_key_still_supported(self):
        # Router accepts either "search" or "name"; keep both paths working.
        templates = [_tmpl("Solar A", "x"), _tmpl("Renewable", "solar")]
        result = _apply_template_filters(templates, {"name": "solar"})
        assert [t.name for t in result] == ["Solar A", "Renewable"]


class TestAssistantIconLocalizationWiring:
    """create/update call AssistantIconService.localize_icon (EPMCDME-16095)."""

    _MGMT = "codemie.rest_api.routers.assistant.management"

    def _request(self, icon_url):
        from codemie.rest_api.models.assistant import AssistantRequest

        return AssistantRequest(
            name="Icon Assistant",
            description="d",
            system_prompt="p",
            project="demo",
            llm_model_type="gpt-4o",
            skip_integration_validation=True,
            icon_url=icon_url,
        )

    def _user(self):
        user = MagicMock(spec=User)
        user.id = "user-123"
        user.username = "testuser"
        user.name = "Test User"
        return user

    def _run_create(self, request, localize):
        from codemie.core.models import Application
        from codemie.rest_api.routers.assistant.management import create_assistant

        app = MagicMock(allowed_models=None, default_model=None)
        calls = MagicMock()

        def fake_save(self, *args, **kwargs):
            self.id = "new-id"
            calls.save()

        with (
            patch(f"{self._MGMT}.project_access_check"),
            patch(f"{self._MGMT}.ensure_application_exists"),
            patch(
                "codemie.service.assistant.assistant_version_service.AssistantVersionService.create_initial_version",
                side_effect=lambda **kw: calls.create_initial_version(kw["request"].icon_url),
            ),
            patch(f"{self._MGMT}.GuardrailService.sync_guardrail_assignments_for_entity"),
            patch(f"{self._MGMT}._track_assistant_management_metric"),
            patch.object(Application, "get_by_id", return_value=app),
            patch.object(Assistant, "save", new=fake_save),
            patch.object(Assistant, "update", new=lambda self: calls.update(self.icon_url)),
            patch.object(Assistant, "delete", new=lambda self: calls.delete()),
            patch(f"{self._MGMT}.AssistantIconService.localize_icon", side_effect=localize) as mock_localize,
        ):
            try:
                response = create_assistant(request, user=self._user())
            except ExtendedHTTPException as e:
                return e, mock_localize, calls
        return response, mock_localize, calls

    def test_create_localizes_after_save_and_before_initial_version(self):
        request = self._request("https://h/api/v1/files/TOKEN")

        _response, mock_localize, calls = self._run_create(request, lambda *a, **kw: "https://h/api/v1/files/NEW")

        args = mock_localize.call_args.args
        assert args[0] == "new-id" and args[1] == "https://h/api/v1/files/TOKEN" and args[2] is None
        assert [c[0] for c in calls.mock_calls] == ["save", "update", "create_initial_version"]
        calls.update.assert_called_once_with("https://h/api/v1/files/NEW")
        calls.create_initial_version.assert_called_once_with("https://h/api/v1/files/NEW")

    def test_create_clone_copies_source_entity_icon_to_new_id(self):
        request = self._request("https://h/api/v1/files/SRC_ENTITY_ICON")

        _response, mock_localize, _calls = self._run_create(request, lambda *a, **kw: "https://h/api/v1/files/COPY")

        assert mock_localize.call_args.args[0] == "new-id"
        assert mock_localize.call_args.args[1] == "https://h/api/v1/files/SRC_ENTITY_ICON"

    def _run_clone(self, request_icon, source_icon, can_read):
        request = self._request(request_icon)
        request.source_assistant_id = "src-id"
        source = MagicMock(spec=Assistant)
        source.icon_url = source_icon
        with (
            patch.object(Assistant, "find_by_id", return_value=source),
            patch(f"{self._MGMT}.Ability") as ability,
            patch(f"{self._MGMT}._update_source_clone_count"),
        ):
            ability.return_value.can.return_value = can_read
            return self._run_create(request, lambda *a, **kw: a[1])

    def test_clone_keeps_the_readable_source_icon_unchanged(self):
        legacy = "https://h/api/v1/files/LEGACY"

        _response, mock_localize, _calls = self._run_clone(legacy, legacy, can_read=True)

        assert mock_localize.call_args.args[1:3] == (legacy, legacy)

    def test_clone_does_not_inherit_from_an_unreadable_source(self):
        legacy = "https://h/api/v1/files/LEGACY"

        _response, mock_localize, _calls = self._run_clone(legacy, legacy, can_read=False)

        assert mock_localize.call_args.args[2] is None

    def test_clone_with_a_different_icon_than_the_source_is_validated(self):
        _response, mock_localize, _calls = self._run_clone(
            "https://h/api/v1/files/OTHER", "https://h/api/v1/files/LEGACY", can_read=True
        )

        assert mock_localize.call_args.args[2] is None

    def test_create_rejection_removes_saved_row_and_surfaces_400(self):
        def reject(*a, **kw):
            raise ExtendedHTTPException(code=400, message="Invalid assistant icon", details="x")

        error, _mock_localize, calls = self._run_create(self._request("https://h/api/v1/files/T"), reject)

        assert isinstance(error, ExtendedHTTPException) and error.code == 400
        calls.delete.assert_called_once()
        calls.create_initial_version.assert_not_called()

    def _run_update(self, request, localize):
        from codemie.rest_api.routers.assistant.management import update_assistant

        existing = MagicMock(spec=Assistant)
        existing.project = "demo"
        existing.icon_url = "https://h/api/v1/files/STORED"
        # Unchanged from the request's own model: the selectability guard's "retained
        # selection" short-circuit applies, so this icon-focused test never has to care
        # about the real model catalog's current status for "gpt-4o".
        existing.llm_model_type = "gpt-4o"
        repo = MagicMock()
        with (
            patch(f"{self._MGMT}.project_access_check"),
            patch(f"{self._MGMT}.get_assistant_by_id_or_raise", return_value=existing),
            patch(f"{self._MGMT}.check_user_can_access_assistant"),
            patch(f"{self._MGMT}._validate_remote_entities_and_raise"),
            patch(f"{self._MGMT}.AssistantRepository", return_value=repo),
            patch(f"{self._MGMT}.category_service"),
            patch(f"{self._MGMT}._filter_invalid_datasources"),
            patch(f"{self._MGMT}.GuardrailService.sync_guardrail_assignments_for_entity"),
            patch(f"{self._MGMT}._track_assistant_management_metric"),
            patch(f"{self._MGMT}.AssistantIconService.localize_icon", side_effect=localize) as mock_localize,
        ):
            try:
                update_assistant("a1", request, background_tasks=MagicMock(), user=self._user())
            except ExtendedHTTPException as e:
                return e, mock_localize, repo
        return None, mock_localize, repo

    def test_update_passes_stored_icon_url_as_current(self):
        request = self._request("https://h/api/v1/files/NEWTOKEN")

        _err, mock_localize, repo = self._run_update(request, lambda *a, **kw: "https://h/api/v1/files/LOCALIZED")

        assert mock_localize.call_args.args[:3] == (
            "a1",
            "https://h/api/v1/files/NEWTOKEN",
            "https://h/api/v1/files/STORED",
        )
        assert repo.update.call_args.args[1].icon_url == "https://h/api/v1/files/LOCALIZED"

    def test_update_rejection_leaves_assistant_unmodified(self):
        def reject(*a, **kw):
            raise ExtendedHTTPException(code=400, message="Invalid assistant icon", details="x")

        err, _mock_localize, repo = self._run_update(self._request("https://h/api/v1/files/T"), reject)

        assert err is not None and err.code == 400
        repo.update.assert_not_called()

    def test_update_without_icon_url_does_not_touch_the_stored_icon(self):
        from codemie.rest_api.models.assistant import AssistantRequest

        request = AssistantRequest(
            name="Icon Assistant",
            description="d",
            system_prompt="p",
            project="demo",
            llm_model_type="gpt-4o",
            skip_integration_validation=True,
        )

        err, mock_localize, repo = self._run_update(request, lambda *a, **kw: "https://h/api/v1/files/LOCALIZED")

        assert err is None
        mock_localize.assert_not_called()
        assert "icon_url" not in request.model_fields_set
        repo.update.assert_called_once()


class TestCreateAssistantModelSelectability:
    """create_assistant must reject an unselectable llm_model_type with a 400."""

    def _build_request(self, llm_model_type="gpt-4o"):
        from codemie.rest_api.models.assistant import AssistantRequest

        return AssistantRequest(
            name="Model Guard Assistant",
            description="Test Description",
            system_prompt="Test Prompt",
            project="demo",
            slug="model-guard-assistant",
            llm_model_type=llm_model_type,
            skip_integration_validation=True,
        )

    def _patches(self):
        return [
            patch("codemie.rest_api.routers.assistant.management.project_access_check"),
            patch("codemie.rest_api.routers.assistant.management.ensure_application_exists"),
            patch("codemie.service.assistant.assistant_version_service.AssistantVersionService.create_initial_version"),
            patch(
                "codemie.rest_api.routers.assistant.management.GuardrailService.sync_guardrail_assignments_for_entity"
            ),
            patch("codemie.rest_api.routers.assistant.management._track_assistant_management_metric"),
        ]

    def _run_create(self, request):
        from codemie.rest_api.routers.assistant.management import create_assistant

        def fake_save(self, *args, **kwargs):
            return MagicMock()

        user = MagicMock(spec=User)
        user.id = "user-123"
        user.username = "testuser"
        user.name = "Test User"

        ctx_managers = self._patches()
        for cm in ctx_managers:
            cm.start()
        try:
            with patch.object(Assistant, "save", new=fake_save):
                return create_assistant(request, user=user)
        finally:
            for cm in ctx_managers:
                cm.stop()

    @patch("codemie.rest_api.routers.assistant.management.llm_service.assert_model_selectable")
    def test_unselectable_model_raises_400_naming_model(self, mock_assert):
        mock_assert.side_effect = ModelNotSelectableError("bad-model", "model is deprecated")
        request = self._build_request(llm_model_type="bad-model")

        with pytest.raises(ExtendedHTTPException) as exc_info:
            self._run_create(request)

        assert exc_info.value.code == 400
        assert "bad-model" in exc_info.value.details

    @pytest.mark.parametrize("model_name", ["retired-model", "dep-retired-model-2025"])
    @pytest.mark.parametrize("model_status", [ModelStatus.DEPRECATED, ModelStatus.DISABLED])
    def test_real_guard_rejects_base_and_deployment_names(self, model_name, model_status):
        model = LLMModel(
            base_name="retired-model", deployment_name="dep-retired-model-2025", enabled=True, status=model_status
        )
        with patch(
            "codemie.rest_api.routers.assistant.management.llm_service.get_all_llm_model_info", return_value=[model]
        ):
            with pytest.raises(ExtendedHTTPException) as exc_info:
                self._run_create(self._build_request(llm_model_type=model_name))

        assert exc_info.value.code == 400
        assert model_name in exc_info.value.details

    @patch("codemie.rest_api.routers.assistant.management.llm_service.assert_model_selectable")
    def test_selectable_model_still_returns_normal_response(self, mock_assert):
        mock_assert.return_value = None
        request = self._build_request(llm_model_type="gpt-4o")

        response = self._run_create(request)

        mock_assert.assert_called_once_with("gpt-4o")
        assert response.message == "Specified assistant saved"


class TestUpdateAssistantModelSelectability:
    """update_assistant must reject an unselectable llm_model_type with a 400,
    but only when the request changes the selected model."""

    def _build_assistant(self):
        assistant = Assistant(
            id="assistant-123",
            name="Test Assistant",
            description="Test Description",
            project="demo",
            system_prompt="Test Prompt",
            slug="test-assistant",
            llm_model_type="gpt-4o",
        )
        assistant.is_global = False
        assistant.context = None
        assistant.mcp_servers = []
        return assistant

    def _build_request(self, llm_model_type="gpt-4o", set_llm_model_type=True):
        from codemie.rest_api.models.assistant import AssistantRequest

        request = AssistantRequest(
            name="Test Assistant",
            description="Test Description",
            system_prompt="Test Prompt",
            project="demo",
            llm_model_type=llm_model_type,
            skip_integration_validation=True,
        )
        if not set_llm_model_type:
            # Simulate a PUT payload that never touched llm_model_type: llm_model_type is
            # required by AssistantRequest validation when type is Codemie, so we can't omit
            # it from construction — instead drop it from model_fields_set directly, which is
            # exactly what the guard inspects to decide whether the field was part of the request.
            request.__pydantic_fields_set__.discard("llm_model_type")
        return request

    def _patches(self, assistant):
        self.repository = MagicMock()
        return [
            patch("codemie.rest_api.routers.assistant.management.project_access_check"),
            patch("codemie.rest_api.routers.assistant.management.get_assistant_by_id_or_raise", return_value=assistant),
            patch("codemie.rest_api.routers.assistant.management.check_user_can_access_assistant"),
            patch("codemie.rest_api.routers.assistant.management._validate_remote_entities_and_raise"),
            patch("codemie.rest_api.routers.assistant.management.AssistantRepository", return_value=self.repository),
            patch("codemie.rest_api.routers.assistant.management.category_service.validate_category_ids"),
            patch(
                "codemie.rest_api.routers.assistant.management.GuardrailService.sync_guardrail_assignments_for_entity"
            ),
            patch("codemie.rest_api.routers.assistant.management._track_assistant_management_metric"),
        ]

    def _run_update(self, request, assistant=None):
        from codemie.rest_api.routers.assistant.management import update_assistant

        assistant = assistant or self._build_assistant()
        user = MagicMock(spec=User)
        user.id = "user-123"
        user.username = "testuser"
        user.name = "Test User"

        ctx_managers = self._patches(assistant)
        for cm in ctx_managers:
            cm.start()
        try:
            return update_assistant(
                assistant_id="assistant-123",
                request=request,
                background_tasks=MagicMock(),
                user=user,
            )
        finally:
            for cm in ctx_managers:
                cm.stop()

    @patch("codemie.rest_api.routers.assistant.management.llm_service.assert_model_selectable")
    def test_unselectable_model_raises_400_naming_model(self, mock_assert):
        mock_assert.side_effect = ModelNotSelectableError("bad-model", "model is deprecated")
        assistant = self._build_assistant()
        request = self._build_request(llm_model_type="bad-model")

        with pytest.raises(ExtendedHTTPException) as exc_info:
            self._run_update(request, assistant=assistant)

        assert exc_info.value.code == 400
        assert "bad-model" in exc_info.value.details

    @pytest.mark.parametrize("model_name", ["retired-model", "dep-retired-model-2025"])
    @pytest.mark.parametrize("model_status", [ModelStatus.DEPRECATED, ModelStatus.DISABLED])
    def test_real_guard_rejects_base_and_deployment_names(self, model_name, model_status):
        model = LLMModel(
            base_name="retired-model", deployment_name="dep-retired-model-2025", enabled=True, status=model_status
        )
        with patch(
            "codemie.rest_api.routers.assistant.management.llm_service.get_all_llm_model_info", return_value=[model]
        ):
            with pytest.raises(ExtendedHTTPException) as exc_info:
                self._run_update(self._build_request(llm_model_type=model_name))

        assert exc_info.value.code == 400
        assert model_name in exc_info.value.details

    @patch("codemie.rest_api.routers.assistant.management.llm_service.assert_model_selectable")
    def test_selectable_model_still_returns_normal_response(self, mock_assert):
        mock_assert.return_value = None
        request = self._build_request(llm_model_type="gpt-4o")

        response = self._run_update(request)

        mock_assert.assert_called_once_with("gpt-4o", previous_model_name="gpt-4o")
        assert response.message == "Specified assistant updated"

    @pytest.mark.parametrize(
        "previous_name,requested_name",
        [
            ("retired-model", "retired-model"),
            ("dep-retired-model-2025", "dep-retired-model-2025"),
            ("retired-model", "dep-retired-model-2025"),
            ("dep-retired-model-2025", "retired-model"),
        ],
    )
    def test_unrelated_edit_keeps_deprecated_model(self, previous_name, requested_name):
        model = LLMModel(
            base_name="retired-model",
            deployment_name="dep-retired-model-2025",
            enabled=True,
            status=ModelStatus.DEPRECATED,
        )
        assistant = self._build_assistant()
        assistant.llm_model_type = previous_name
        request = self._build_request(llm_model_type=requested_name)
        request.system_prompt = "Updated prompt with the existing model"

        with patch(
            "codemie.rest_api.routers.assistant.management.llm_service.get_all_llm_model_info", return_value=[model]
        ):
            response = self._run_update(request, assistant=assistant)

        assert response.message == "Specified assistant updated"
        self.repository.update.assert_called_once()
        assert self.repository.update.call_args.args[:2] == (assistant, request)

    @patch("codemie.rest_api.routers.assistant.management.llm_service.assert_model_selectable")
    def test_unselectable_model_does_not_persist_the_update(self, mock_assert):
        """CR-008: repository.update() must not run before the guard raises - an unselectable
        model update must not be committed."""
        mock_assert.side_effect = ModelNotSelectableError("bad-model", "model is deprecated")
        assistant = self._build_assistant()
        request = self._build_request(llm_model_type="bad-model")

        with patch("codemie.rest_api.routers.assistant.management.AssistantRepository") as mock_repo_cls:
            mock_repo_instance = mock_repo_cls.return_value
            ctx_managers = [
                patch("codemie.rest_api.routers.assistant.management.project_access_check"),
                patch(
                    "codemie.rest_api.routers.assistant.management.get_assistant_by_id_or_raise", return_value=assistant
                ),
                patch("codemie.rest_api.routers.assistant.management.check_user_can_access_assistant"),
                patch("codemie.rest_api.routers.assistant.management._validate_remote_entities_and_raise"),
                patch("codemie.rest_api.routers.assistant.management.category_service.validate_category_ids"),
                patch(
                    "codemie.rest_api.routers.assistant.management.GuardrailService.sync_guardrail_assignments_for_entity"
                ),
                patch("codemie.rest_api.routers.assistant.management._track_assistant_management_metric"),
            ]
            for cm in ctx_managers:
                cm.start()
            try:
                from codemie.rest_api.routers.assistant.management import update_assistant

                user = MagicMock(spec=User)
                user.id = "user-123"
                user.username = "testuser"
                user.name = "Test User"

                with pytest.raises(ExtendedHTTPException):
                    update_assistant(
                        assistant_id="assistant-123",
                        request=request,
                        background_tasks=MagicMock(),
                        user=user,
                    )
            finally:
                for cm in ctx_managers:
                    cm.stop()

        mock_repo_instance.update.assert_not_called()

    @patch("codemie.rest_api.routers.assistant.management.llm_service.assert_model_selectable")
    def test_update_not_touching_model_field_skips_guard(self, mock_assert):
        # llm_model_type absent from the request payload -> guard must not run,
        # so unrelated updates never get blocked by model selectability.
        request = self._build_request(set_llm_model_type=False)

        response = self._run_update(request)

        mock_assert.assert_not_called()
        assert response.message == "Specified assistant updated"


def _mcp_user():
    from codemie.rest_api.security.user import User

    user = MagicMock(spec=User)
    user.is_admin = False
    user.is_external_user = False
    user.project_names = ["demo"]
    return user


def _call_index(filters_value, mock_repo_class):
    from codemie.rest_api.routers.assistant.catalog import index_assistants

    mock_repo = MagicMock()
    mock_repo_class.return_value = mock_repo
    mock_repo.query.return_value = {"data": [], "pagination": {"total": 0}}
    index_assistants(filters=filters_value, user=_mcp_user())
    return mock_repo


@pytest.mark.parametrize(
    "raw, expected",
    [
        ('["a", "b"]', ["a", "b"]),
        ('["a", "a", " ", "b"]', ["a", "b"]),
        ('"a"', ["a"]),  # a bare string is one id
        ('[]', None),  # an empty list is no filter (the UI sends it)
        ('["  ", ""]', [""]),  # a list of only blanks is a filter that matches nothing
        ('["known", "unknown"]', ["known", "unknown"]),  # unknown ids are kept, never checked
    ],
)
@patch("codemie.rest_api.models.mcp_config.MCPConfig.find_by_id")
@patch("codemie.rest_api.routers.assistant.catalog.AssistantRepository")
def test_index_assistants_normalises_mcp_config_ids(mock_repo_class, mock_find_by_id, raw, expected):
    mock_repo = _call_index('{"mcp_config_ids": %s}' % raw, mock_repo_class)

    assert mock_repo.query.call_args[1]["filters"]["mcp_config_ids"] == expected
    mock_find_by_id.assert_not_called()


@pytest.mark.parametrize(
    "filters_value",
    [None, "{}", '{"mcp_config_ids": ""}', '{"mcp_config_ids": null}', '{"mcp_config_id": ["a"]}'],
)
@patch("codemie.rest_api.routers.assistant.catalog.AssistantRepository")
def test_index_assistants_absent_mcp_config_ids_means_no_filter(mock_repo_class, filters_value):
    mock_repo = _call_index(filters_value, mock_repo_class)

    filters = mock_repo.query.call_args[1]["filters"] or {}
    assert filters.get("mcp_config_ids") is None


@pytest.mark.parametrize("bad", ["5", '["a", 1]', "{}", json.dumps([f"id-{i}" for i in range(401)])])
@patch("codemie.rest_api.routers.assistant.catalog.AssistantRepository")
def test_index_assistants_invalid_mcp_config_ids_returns_400(mock_repo_class, bad):
    from codemie.core.exceptions import ExtendedHTTPException

    with pytest.raises(ExtendedHTTPException) as exc_info:
        _call_index('{"mcp_config_ids": %s}' % bad, mock_repo_class)

    assert exc_info.value.code == 400
    assert exc_info.value.message == "Invalid mcp_config_ids format"
    mock_repo_class.return_value.query.assert_not_called()
