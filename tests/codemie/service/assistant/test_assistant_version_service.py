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

"""Unit tests for AssistantVersionService"""

from datetime import datetime, UTC
from unittest.mock import MagicMock, patch

import pytest

from codemie.core.exceptions import ExtendedHTTPException
from codemie.core.models import CreatedByUser
from codemie.rest_api.models.assistant import (
    Assistant,
    AssistantConfiguration,
    AssistantRequest,
    AssistantType,
    AssistantVersionHistoryResponse,
    CodeMinionConfig,
    Context,
    ContextType,
    ToolKitDetails,
    MCPServerDetails,
)
from codemie.rest_api.models.settings import CredentialValues, Settings, SettingType
from codemie.rest_api.security.user import User
from codemie.service.assistant.assistant_version_compare_service import AssistantVersionCompareService
from codemie.service.assistant.assistant_version_service import AssistantVersionService
from codemie_tools.base.models import CredentialTypes


@pytest.fixture
def mock_user():
    """Mock user for testing"""
    return User(id="test-user", username="testuser", name="Test User", project_names=["demo"])


@pytest.fixture
def mock_assistant():
    """Mock assistant for testing"""
    assistant = MagicMock(spec=Assistant)
    assistant.id = "assistant-123"
    assistant.name = "Test Assistant"
    assistant.description = "Test Description"
    assistant.system_prompt = "Test Prompt"
    assistant.version_count = 1
    assistant.llm_model_type = "gpt-4"
    assistant.enable_image_generation = False
    assistant.image_generation_model = None
    assistant.temperature = 0.7
    assistant.top_p = 0.9
    assistant.effort = "low"
    assistant.context = []
    assistant.toolkits = []
    assistant.mcp_servers = []
    assistant.assistant_ids = []
    assistant.conversation_starters = []
    assistant.bedrock = None
    assistant.agent_card = None
    assistant.created_date = datetime(2024, 1, 1, 12, 0, 0, tzinfo=UTC)
    assistant.updated_date = None
    # Mock model_dump to return the assistant data
    assistant.model_dump.return_value = {
        "id": assistant.id,
        "name": assistant.name,
        "description": assistant.description,
        "system_prompt": assistant.system_prompt,
        "version_count": assistant.version_count,
        "llm_model_type": assistant.llm_model_type,
        "enable_image_generation": assistant.enable_image_generation,
        "image_generation_model": assistant.image_generation_model,
        "temperature": assistant.temperature,
        "top_p": assistant.top_p,
        "context": assistant.context,
        "toolkits": assistant.toolkits,
        "mcp_servers": assistant.mcp_servers,
        "assistant_ids": assistant.assistant_ids,
        "conversation_starters": assistant.conversation_starters,
        "bedrock": assistant.bedrock,
        "agent_card": assistant.agent_card,
        "created_date": assistant.created_date,
        "updated_date": assistant.updated_date,
    }
    return assistant


@pytest.fixture
def mock_assistant_request():
    """Mock assistant request for testing"""
    return AssistantRequest(
        name="Test Assistant",
        description="Updated Description",
        system_prompt="Updated Prompt",
        llm_model_type="gpt-4",
        enable_image_generation=True,
        image_generation_model="gpt-image-1",
        temperature=0.8,
        top_p=0.95,
        effort="high",
        context=[],
        toolkits=[],
        mcp_servers=[],
        assistant_ids=[],
        conversation_starters=["Hello!", "How are you?"],
    )


@pytest.fixture
def mock_config():
    """Mock configuration for testing"""
    config = MagicMock(spec=AssistantConfiguration)
    config.id = "config-123"
    config.assistant_id = "assistant-123"
    config.version_number = 1
    config.description = "Test Description"
    config.system_prompt = "Test Prompt"
    config.llm_model_type = "gpt-4"
    config.enable_image_generation = True
    config.image_generation_model = "gpt-image-1"
    config.temperature = 0.7
    config.top_p = 0.9
    config.effort = "medium"
    config.context = []
    config.toolkits = []
    config.mcp_servers = []
    config.assistant_ids = []
    config.conversation_starters = []
    config.bedrock = None
    config.agent_card = None
    config.codeminion = None
    config.bedrock_agentcore_runtime = None
    config.created_date = datetime(2024, 1, 1, 12, 0, 0, tzinfo=UTC)
    config.created_by = CreatedByUser(id="test-user", username="testuser", name="Test User")
    config.change_notes = "Initial version"
    return config


class TestCreateInitialVersion:
    """Tests for create_initial_version method"""

    @patch('codemie.service.assistant.assistant_version_service.AssistantConfiguration')
    def test_create_initial_version_success(self, mock_config_class, mock_assistant, mock_assistant_request, mock_user):
        """Test successful creation of initial version"""
        # Setup
        mock_config_instance = MagicMock()
        mock_config_class.return_value = mock_config_instance

        # Execute
        result = AssistantVersionService.create_initial_version(
            assistant=mock_assistant, request=mock_assistant_request, user=mock_user
        )

        # Verify return value is the created config
        assert result == mock_config_instance

        # Verify configuration creation
        mock_config_class.assert_called_once()
        call_kwargs = mock_config_class.call_args[1]
        assert call_kwargs['assistant_id'] == mock_assistant.id
        assert call_kwargs['version_number'] == 1
        assert call_kwargs['description'] == mock_assistant_request.description
        assert call_kwargs['system_prompt'] == mock_assistant_request.system_prompt
        assert call_kwargs['enable_image_generation'] is True
        assert call_kwargs['image_generation_model'] == "gpt-image-1"
        assert call_kwargs['effort'] == "high"
        assert call_kwargs['change_notes'] == "Initial version"
        mock_config_instance.save.assert_called_once()

    @patch('codemie.service.assistant.assistant_version_service.AssistantConfiguration')
    def test_create_initial_version_carries_disabled_context_tools(self, mock_config_class, mock_assistant, mock_user):
        """Version 1 keeps the deselected default tools from the request"""
        request = AssistantRequest(
            name="Test Assistant",
            description="d",
            system_prompt="Test Prompt",
            llm_model_type="gpt-4",
            disabled_context_tools=["search_kb"],
        )
        mock_config_class.return_value = MagicMock()

        AssistantVersionService.create_initial_version(assistant=mock_assistant, request=request, user=mock_user)

        assert mock_config_class.call_args[1]['disabled_context_tools'] == ["search_kb"]

    @patch('codemie.service.assistant.assistant_version_service.AssistantConfiguration')
    def test_create_initial_version_with_none_description(self, mock_config_class, mock_assistant, mock_user):
        """Test creation with None description in request"""
        # Setup request with None description
        request = AssistantRequest(
            name="Test Assistant",
            description=None,
            system_prompt="Test Prompt",
            llm_model_type="gpt-4",
        )
        mock_config_instance = MagicMock()
        mock_config_class.return_value = mock_config_instance

        # Execute
        result = AssistantVersionService.create_initial_version(
            assistant=mock_assistant, request=request, user=mock_user
        )

        # Verify return value
        assert result == mock_config_instance

        # Verify empty string used for None description
        call_kwargs = mock_config_class.call_args[1]
        assert call_kwargs['description'] == ""
        assert call_kwargs['system_prompt'] == "Test Prompt"
        assert call_kwargs['enable_image_generation'] is False

    @patch('codemie.service.assistant.assistant_version_service.AssistantConfiguration')
    def test_create_initial_version_with_complex_fields(self, mock_config_class, mock_assistant, mock_user):
        """Test creation with complex fields like toolkits and context"""
        # Setup request with complex fields
        request = AssistantRequest(
            name="Test Assistant",
            description="Test",
            system_prompt="Test Prompt",
            llm_model_type="gpt-4",
            context=[Context(name="test-repo", context_type=ContextType.CODE)],
            toolkits=[ToolKitDetails(toolkit="General", tools=[], label="General Tools")],
            mcp_servers=[MCPServerDetails(name="test-mcp", enabled=True)],
            assistant_ids=["sub-assistant-1"],
            conversation_starters=["Hello!", "Hi!"],
        )
        mock_config_instance = MagicMock()
        mock_config_class.return_value = mock_config_instance

        # Execute
        result = AssistantVersionService.create_initial_version(
            assistant=mock_assistant, request=request, user=mock_user
        )

        # Verify return value
        assert result == mock_config_instance

        # Verify complex fields are passed correctly
        call_kwargs = mock_config_class.call_args[1]
        assert len(call_kwargs['context']) == 1
        assert len(call_kwargs['toolkits']) == 1
        assert len(call_kwargs['mcp_servers']) == 1
        assert len(call_kwargs['assistant_ids']) == 1
        assert len(call_kwargs['conversation_starters']) == 2


class TestCreateNewVersion:
    """Tests for create_new_version method"""

    @patch('codemie.service.assistant.assistant_version_service.AssistantConfiguration')
    def test_create_new_version_success(self, mock_config_class, mock_assistant, mock_assistant_request, mock_user):
        """Test successful creation of new version"""
        # Setup
        mock_assistant.version_count = 2
        mock_config_instance = MagicMock()
        mock_config_class.return_value = mock_config_instance
        mock_config_class.get_latest_version_number.return_value = 2

        # Execute
        result = AssistantVersionService.create_new_version(
            assistant=mock_assistant, request=mock_assistant_request, user=mock_user, change_notes="Test changes"
        )

        # Verify return value is the created config
        assert result == mock_config_instance

        mock_config_class.get_latest_version_number.assert_called_once_with(mock_assistant.id)

        # Verify configuration creation
        call_kwargs = mock_config_class.call_args[1]
        assert call_kwargs['version_number'] == 3  # latest_version + 1
        assert call_kwargs['change_notes'] == "Test changes"
        assert call_kwargs['effort'] == "high"
        mock_config_instance.save.assert_called_once()
        mock_assistant.update.assert_called_once()
        assert mock_assistant.version_count == 3

    @patch('codemie.service.assistant.assistant_version_service.AssistantConfiguration')
    def test_create_new_version_default_change_notes(
        self, mock_config_class, mock_assistant, mock_assistant_request, mock_user
    ):
        """Test creation with default change notes"""
        # Setup
        mock_config_instance = MagicMock()
        mock_config_class.return_value = mock_config_instance
        # Mock get_latest_version_number
        mock_config_class.get_latest_version_number.return_value = 1

        # Execute
        result = AssistantVersionService.create_new_version(
            assistant=mock_assistant, request=mock_assistant_request, user=mock_user
        )

        # Verify return value
        assert result == mock_config_instance

        # Verify default change notes
        call_kwargs = mock_config_class.call_args[1]
        assert call_kwargs['change_notes'] == "Configuration updated"

    @patch('codemie.service.assistant.assistant_version_service.AssistantConfiguration')
    @patch('codemie.service.assistant.assistant_version_service.datetime')
    def test_create_new_version_updates_timestamp(
        self, mock_datetime, mock_config_class, mock_assistant, mock_assistant_request, mock_user
    ):
        """Test that updated_date is set correctly"""
        # Setup
        fixed_time = datetime(2024, 6, 15, 10, 30, 0, tzinfo=UTC)
        mock_datetime.now.return_value = fixed_time
        mock_config_instance = MagicMock()
        mock_config_class.return_value = mock_config_instance
        # Mock get_latest_version_number
        mock_config_class.get_latest_version_number.return_value = 1

        # Execute
        result = AssistantVersionService.create_new_version(
            assistant=mock_assistant, request=mock_assistant_request, user=mock_user
        )

        # Verify return value
        assert result == mock_config_instance

        # Verify timestamp was updated
        mock_datetime.now.assert_called_once_with(UTC)
        assert mock_assistant.updated_date == fixed_time


class TestGetVersion:
    """Tests for get_version method"""

    @patch('codemie.service.assistant.assistant_version_service.AssistantConfiguration')
    def test_get_version_success(self, mock_config_class, mock_config):
        """Test successful retrieval of version"""
        # Setup
        mock_config_class.get_by_assistant_and_version.return_value = mock_config

        # Execute
        result = AssistantVersionService.get_version("assistant-123", 1)

        # Verify
        mock_config_class.get_by_assistant_and_version.assert_called_once_with("assistant-123", 1)
        assert result == mock_config

    @patch('codemie.service.assistant.assistant_version_service.AssistantConfiguration')
    def test_get_version_not_found(self, mock_config_class):
        """Test version not found raises exception"""
        # Setup
        mock_config_class.get_by_assistant_and_version.return_value = None

        # Execute & Verify
        with pytest.raises(ExtendedHTTPException) as exc_info:
            AssistantVersionService.get_version("assistant-123", 5)

        assert exc_info.value.code == 404
        assert "Version not found" in exc_info.value.message
        assert "Version 5" in exc_info.value.details


class TestGetCurrentVersion:
    """Tests for get_current_version method"""

    @patch('codemie.service.assistant.assistant_version_service.AssistantConfiguration')
    def test_get_current_version_success(self, mock_config_class, mock_config):
        """Test successful retrieval of current version"""
        # Setup
        mock_config_class.get_current_version.return_value = mock_config

        # Execute
        result = AssistantVersionService.get_current_version("assistant-123")

        # Verify
        mock_config_class.get_current_version.assert_called_once_with("assistant-123")
        assert result == mock_config

    @patch('codemie.service.assistant.assistant_version_service.AssistantConfiguration')
    def test_get_current_version_not_found(self, mock_config_class):
        """Test no versions found raises exception"""
        # Setup
        mock_config_class.get_current_version.return_value = None

        # Execute & Verify
        with pytest.raises(ExtendedHTTPException) as exc_info:
            AssistantVersionService.get_current_version("assistant-123")

        assert exc_info.value.code == 404
        assert "No versions found" in exc_info.value.message


class TestGetVersionHistory:
    """Tests for get_version_history method"""

    @patch('codemie.service.assistant.assistant_version_service.AssistantConfiguration')
    def test_get_version_history_success(self, mock_config_class, mock_assistant, mock_config):
        """Test successful retrieval of version history"""
        # Setup
        mock_assistant.version_count = 3
        mock_config_class.get_version_history.return_value = [mock_config]

        # Execute
        result = AssistantVersionService.get_version_history(assistant=mock_assistant, page=0, per_page=20)

        # Verify
        mock_config_class.get_version_history.assert_called_once_with(mock_assistant.id, 0, 20)
        assert isinstance(result, AssistantVersionHistoryResponse)
        assert result.assistant_id == mock_assistant.id
        assert result.assistant_name == mock_assistant.name
        assert result.total_versions == 3
        assert len(result.versions) == 1

    @patch('codemie.service.assistant.assistant_version_service.AssistantConfiguration')
    def test_get_version_history_pagination(self, mock_config_class, mock_assistant):
        """Test pagination parameters are passed correctly"""
        # Setup
        mock_config_class.get_version_history.return_value = []

        # Execute
        result = AssistantVersionService.get_version_history(assistant=mock_assistant, page=2, per_page=10)

        # Verify return value
        assert isinstance(result, AssistantVersionHistoryResponse)
        assert result.assistant_id == mock_assistant.id
        assert result.assistant_name == mock_assistant.name
        assert len(result.versions) == 0

        # Verify pagination params
        mock_config_class.get_version_history.assert_called_once_with(mock_assistant.id, 2, 10)


class TestRollbackToVersion:
    """Tests for rollback_to_version method"""

    @patch('codemie.service.assistant.assistant_version_service.AssistantConfiguration')
    @patch.object(AssistantVersionService, 'get_version')
    def test_rollback_to_version_success(
        self, mock_get_version, mock_config_class, mock_assistant, mock_config, mock_user
    ):
        """Test successful rollback to previous version"""
        # Setup
        mock_assistant.version_count = 3
        mock_get_version.return_value = mock_config
        mock_new_config = MagicMock()
        mock_config_class.return_value = mock_new_config

        # Execute
        result, _ = AssistantVersionService.rollback_to_version(
            assistant=mock_assistant, target_version_number=1, user=mock_user
        )

        # Verify return value is the created config
        assert result == mock_new_config

        # Verify rollback behavior
        mock_get_version.assert_called_once_with(mock_assistant.id, 1)
        call_kwargs = mock_config_class.call_args[1]
        assert call_kwargs['version_number'] == 4  # version_count + 1
        assert "Rolled back to version 1" in call_kwargs['change_notes']
        mock_new_config.save.assert_called_once()
        mock_assistant.update.assert_called_once()
        assert mock_assistant.version_count == 4

    @pytest.mark.parametrize(
        "gate_on, status, expect_re_submit",
        [
            (True, "APPROVED", True),
            (True, "PENDING_REVIEW", True),
            # An open submission is protected even if the gate was switched off meanwhile.
            (False, "PENDING_REVIEW", True),
            (True, "DRAFT", False),
            (False, "APPROVED", False),
        ],
    )
    @patch('codemie.service.marketplace_management.queue_service.MarketplaceQueueService')
    @patch('codemie.service.assistant.assistant_version_service.AssistantConfiguration')
    @patch.object(AssistantVersionService, 'get_version')
    def test_rollback_re_submits_approved_with_gate_on_and_pending_always(
        self,
        mock_get_version,
        mock_config_class,
        mock_queue_cls,
        gate_on,
        status,
        expect_re_submit,
        mock_assistant,
        mock_config,
        mock_user,
    ):
        mock_assistant.version_count = 3
        mock_assistant.marketplace_status = status
        mock_assistant.marketplace_version = 7
        mock_assistant.is_global = True
        mock_get_version.return_value = mock_config

        with patch('codemie.service.assistant.assistant_version_service.is_approval_gate_armed', return_value=gate_on):
            AssistantVersionService.rollback_to_version(
                assistant=mock_assistant, target_version_number=1, user=mock_user
            )

        # Visibility is never touched here; the queue service owns it.
        assert mock_assistant.is_global is True
        assert mock_assistant.marketplace_status == status
        assert mock_assistant.marketplace_version == 7
        mock_assistant.refresh_marketplace_columns_from_db.assert_called_once()
        re_submit = mock_queue_cls.return_value.re_submit
        if expect_re_submit:
            re_submit.assert_called_once()
            assert re_submit.call_args.kwargs["expected_version"] == 7
        else:
            re_submit.assert_not_called()

    @staticmethod
    def _toggle(restricted: bool) -> MagicMock:
        toggle = MagicMock()
        toggle.is_component_enabled.return_value = restricted
        return toggle

    @patch('codemie.service.assistant.assistant_version_service.AssistantConfiguration')
    @patch.object(AssistantVersionService, 'get_version')
    def test_rollback_restricted_mode_refuses_version_with_handwritten_mcp_server(
        self, mock_get_version, mock_config_class, mock_assistant, mock_config, mock_user
    ):
        """A saved hand-written server must not come back through a rollback while restricted mode is on."""
        from codemie.core.exceptions import ValidationException
        from codemie.rest_api.models.assistant import MCPServerDetails

        mock_assistant.version_count = 3
        mock_config.mcp_servers = [MCPServerDetails(name="rogue", command="npx", enabled=True)]
        mock_get_version.return_value = mock_config

        with patch("codemie.service.mcp.access_control.customer_config", self._toggle(True)):
            with pytest.raises(ValidationException, match="rogue") as exc:
                AssistantVersionService.rollback_to_version(
                    assistant=mock_assistant, target_version_number=1, user=mock_user
                )

        # The user cannot edit a stored version: the message must say so, not advise "remove it"
        assert "Can't restore this version" in str(exc.value)
        assert "Choose a version without them" in str(exc.value)
        assert "mcp_config_id" not in str(exc.value)
        mock_config_class.assert_not_called()  # no new version row built
        mock_assistant.update.assert_not_called()  # master record untouched
        assert mock_assistant.version_count == 3

    @patch('codemie.service.assistant.assistant_version_service.AssistantConfiguration')
    @patch.object(AssistantVersionService, 'get_version')
    def test_rollback_restricted_mode_allows_version_with_catalog_ref_server(
        self, mock_get_version, mock_config_class, mock_assistant, mock_config, mock_user
    ):
        """A clean catalogue reference is still restorable."""
        from codemie.rest_api.models.assistant import MCPServerDetails

        mock_assistant.version_count = 3
        mock_config.mcp_servers = [MCPServerDetails(name="cat", enabled=True, mcp_config_id="cfg-1")]
        mock_get_version.return_value = mock_config

        with patch("codemie.service.mcp.access_control.customer_config", self._toggle(True)):
            AssistantVersionService.rollback_to_version(
                assistant=mock_assistant, target_version_number=1, user=mock_user
            )

        mock_assistant.update.assert_called_once()
        assert mock_assistant.version_count == 4

    @patch('codemie.service.assistant.assistant_version_service.AssistantConfiguration')
    @patch.object(AssistantVersionService, 'get_version')
    def test_rollback_open_mode_restores_version_with_handwritten_mcp_server(
        self, mock_get_version, mock_config_class, mock_assistant, mock_config, mock_user
    ):
        """Toggle off: rollback behaves exactly as before."""
        from codemie.rest_api.models.assistant import MCPServerDetails

        mock_assistant.version_count = 3
        mock_config.mcp_servers = [MCPServerDetails(name="ok", command="npx", enabled=True)]
        mock_get_version.return_value = mock_config

        with patch("codemie.service.mcp.access_control.customer_config", self._toggle(False)):
            AssistantVersionService.rollback_to_version(
                assistant=mock_assistant, target_version_number=1, user=mock_user
            )

        mock_assistant.update.assert_called_once()
        assert mock_assistant.version_count == 4

    @pytest.mark.parametrize(
        "has_grants,personal,refused",
        [(True, True, True), (True, False, False), (False, True, False)],
    )
    @patch('codemie.service.assistant.assistant_version_service.AssistantConfiguration')
    @patch.object(AssistantVersionService, 'get_version')
    def test_rollback_personal_integration_guard_on_shared_assistant(
        self, mock_get_version, mock_config_class, mock_assistant, mock_config, mock_user, has_grants, personal, refused
    ):
        """A rollback must not bring personal integrations back onto an assistant shared with named users."""
        from codemie.service.assistant.assistant_share_service import AssistantShareService

        mock_assistant.version_count = 3
        mock_get_version.return_value = mock_config

        with (
            patch.object(AssistantShareService, "has_named_grants", return_value=has_grants),
            patch.object(
                AssistantShareService, "assistant_uses_personal_integration", return_value=personal
            ) as uses_personal,
        ):
            if refused:
                with pytest.raises(ExtendedHTTPException) as exc:
                    AssistantVersionService.rollback_to_version(
                        assistant=mock_assistant, target_version_number=1, user=mock_user
                    )
                assert exc.value.code == 400
                assert "personal integrations" in exc.value.message.lower()
                mock_config_class.assert_not_called()
                mock_assistant.update.assert_not_called()
                assert mock_assistant.version_count == 3
            else:
                AssistantVersionService.rollback_to_version(
                    assistant=mock_assistant, target_version_number=1, user=mock_user
                )
                mock_assistant.update.assert_called_once()

        if has_grants:
            uses_personal.assert_called_once_with(mock_config)

    @patch('codemie.service.assistant.assistant_version_service.AssistantConfiguration')
    @patch.object(AssistantVersionService, 'get_version')
    def test_rollback_disables_link_with_deleted_catalog_config_and_reports_it(
        self, mock_get_version, mock_config_class, mock_assistant, mock_user
    ):
        """A link whose catalogue entry is gone no longer blocks rollback: it comes back disabled and is reported."""
        link = MCPServerDetails(name="gone", enabled=True, mcp_config_id="cfg-gone")
        target = AssistantConfiguration(
            assistant_id="assistant-123",
            version_number=1,
            description="d",
            system_prompt="p",
            llm_model_type="gpt-4",
            mcp_servers=[link],
        )
        mock_assistant.version_count = 3
        mock_get_version.return_value = target

        with (
            patch("codemie.service.mcp.access_control.MCPConfig.get_by_ids", return_value=[]),
            patch("codemie.service.mcp.access_control.MCPAccessControlService.adjust_usage", create=True) as usage,
        ):
            new_config, report = AssistantVersionService.rollback_to_version(
                assistant=mock_assistant, target_version_number=1, user=mock_user
            )

        new_servers = mock_config_class.call_args[1]['mcp_servers']
        assert [(s.name, s.enabled) for s in new_servers] == [("gone", False)]
        assert [(s.name, s.enabled) for s in mock_assistant.mcp_servers] == [("gone", False)]
        assert [(r.name, r.mcp_config_id, r.reason) for r in report] == [("gone", "cfg-gone", "missing")]
        # The loaded target version is never written
        assert target.mcp_servers == [link]
        assert link.enabled is True
        usage.assert_not_called()
        mock_assistant.update.assert_called_once()

    @patch.object(AssistantVersionService, 'get_version')
    def test_rollback_to_current_version_fails(self, mock_get_version, mock_assistant, mock_user):
        """Test rollback to current version raises exception"""
        # Setup
        mock_assistant.version_count = 3

        # Execute & Verify
        with pytest.raises(ExtendedHTTPException) as exc_info:
            AssistantVersionService.rollback_to_version(
                assistant=mock_assistant, target_version_number=3, user=mock_user
            )

        assert exc_info.value.code == 400
        assert "Cannot rollback to current version" in exc_info.value.message

    @patch.object(AssistantVersionService, 'get_version')
    def test_rollback_to_invalid_version_fails(self, mock_get_version, mock_assistant, mock_user):
        """Test rollback to invalid version number raises exception"""
        # Setup
        mock_assistant.version_count = 3

        # Execute & Verify - version too high
        with pytest.raises(ExtendedHTTPException) as exc_info:
            AssistantVersionService.rollback_to_version(
                assistant=mock_assistant, target_version_number=5, user=mock_user
            )

        assert exc_info.value.code == 400
        assert "Invalid version number" in exc_info.value.message

        # Execute & Verify - version too low
        with pytest.raises(ExtendedHTTPException) as exc_info:
            AssistantVersionService.rollback_to_version(
                assistant=mock_assistant, target_version_number=0, user=mock_user
            )

        assert exc_info.value.code == 400
        assert "Invalid version number" in exc_info.value.message

    @patch('codemie.service.assistant.assistant_version_service.AssistantConfiguration')
    @patch.object(AssistantVersionService, 'get_version')
    def test_rollback_with_custom_change_notes(
        self, mock_get_version, mock_config_class, mock_assistant, mock_config, mock_user
    ):
        """Test rollback with custom change notes"""
        # Setup
        mock_assistant.version_count = 3
        mock_get_version.return_value = mock_config
        mock_new_config = MagicMock()
        mock_config_class.return_value = mock_new_config

        # Execute
        result, _ = AssistantVersionService.rollback_to_version(
            assistant=mock_assistant, target_version_number=1, user=mock_user, change_notes="Custom rollback reason"
        )

        # Verify return value is the created config
        assert result == mock_new_config

        # Verify custom change notes
        call_kwargs = mock_config_class.call_args[1]
        assert call_kwargs['change_notes'] == "Custom rollback reason"

    @patch('codemie.service.assistant.assistant_version_service.AssistantConfiguration')
    @patch.object(AssistantVersionService, 'get_version')
    def test_rollback_copies_all_fields(self, mock_get_version, mock_config_class, mock_assistant, mock_user):
        """Test rollback copies all configuration fields from target version"""
        # Setup target config with specific values
        target_config = MagicMock(spec=AssistantConfiguration)
        target_config.description = "Old Description"
        target_config.system_prompt = "Old Prompt"
        target_config.llm_model_type = "gpt-3.5-turbo"
        target_config.temperature = 0.5
        target_config.top_p = 0.8
        target_config.effort = "max"
        target_config.context = [Context(name="old-repo", context_type=ContextType.CODE)]
        target_config.toolkits = []
        target_config.mcp_servers = []
        target_config.assistant_ids = ["old-sub"]
        target_config.conversation_starters = ["Old starter"]
        target_config.bedrock = None
        target_config.agent_card = None
        target_config.codeminion = None
        target_config.bedrock_agentcore_runtime = None

        mock_assistant.version_count = 2
        mock_get_version.return_value = target_config
        mock_new_config = MagicMock()
        mock_config_class.return_value = mock_new_config

        # Execute
        result, _ = AssistantVersionService.rollback_to_version(
            assistant=mock_assistant, target_version_number=1, user=mock_user
        )

        # Verify return value is the created config
        assert result == mock_new_config

        # Verify all fields copied
        call_kwargs = mock_config_class.call_args[1]
        assert call_kwargs['description'] == "Old Description"
        assert call_kwargs['system_prompt'] == "Old Prompt"
        assert call_kwargs['llm_model_type'] == "gpt-3.5-turbo"
        assert call_kwargs['enable_image_generation'] == target_config.enable_image_generation
        assert call_kwargs['temperature'] == 0.5
        assert call_kwargs['top_p'] == 0.8
        assert call_kwargs['effort'] == "max"
        assert len(call_kwargs['context']) == 1
        assert call_kwargs['assistant_ids'] == ["old-sub"]


class TestApplyVersionToAssistant:
    """Tests for apply_version_to_assistant method"""

    @patch.object(AssistantVersionService, 'get_version')
    def test_apply_version_to_assistant_success(self, mock_get_version, mock_assistant, mock_config):
        """Test successful application of version to assistant"""
        # Setup
        mock_get_version.return_value = mock_config

        # Execute
        result = AssistantVersionService.apply_version_to_assistant(assistant=mock_assistant, version_number=1)

        # Verify
        mock_get_version.assert_called_once_with(mock_assistant.id, 1)
        # Verify the returned instance has the version configuration applied
        assert result.description == mock_config.description
        assert result.system_prompt == mock_config.system_prompt
        assert result.llm_model_type == mock_config.llm_model_type
        assert result.temperature == mock_config.temperature
        assert result.top_p == mock_config.top_p
        assert result.effort == mock_config.effort
        assert result.context == mock_config.context
        assert result.toolkits == mock_config.toolkits
        assert result.mcp_servers == mock_config.mcp_servers
        assert result.assistant_ids == mock_config.assistant_ids
        assert result.conversation_starters == mock_config.conversation_starters
        assert result.bedrock == mock_config.bedrock
        assert result.agent_card == mock_config.agent_card
        assert result.version == mock_config.version_number
        # Verify original assistant was not modified (new instance was created)
        assert result is not mock_assistant

    @patch.object(AssistantVersionService, 'get_version')
    def test_apply_version_not_found_raises_exception(self, mock_get_version, mock_assistant):
        """Test applying non-existent version raises exception"""
        # Setup
        mock_get_version.side_effect = ExtendedHTTPException(
            code=404, message="Version not found", details="Test error"
        )

        # Execute & Verify
        with pytest.raises(ExtendedHTTPException):
            AssistantVersionService.apply_version_to_assistant(assistant=mock_assistant, version_number=99)

    @pytest.mark.parametrize(
        "has_grants,personal,refused",
        [(True, True, True), (True, False, False), (False, True, False)],
    )
    @patch.object(AssistantVersionService, 'get_version')
    def test_apply_version_personal_integration_guard_on_shared_assistant(
        self, mock_get_version, mock_assistant, mock_config, has_grants, personal, refused
    ):
        """Chatting with an older version must not run its personal integrations on a shared assistant."""
        from codemie.service.assistant.assistant_share_service import AssistantShareService

        mock_get_version.return_value = mock_config

        with (
            patch.object(AssistantShareService, "has_named_grants", return_value=has_grants),
            patch.object(
                AssistantShareService, "assistant_uses_personal_integration", return_value=personal
            ) as uses_personal,
        ):
            if refused:
                with pytest.raises(ExtendedHTTPException) as exc:
                    AssistantVersionService.apply_version_to_assistant(assistant=mock_assistant, version_number=1)
                assert exc.value.code == 400
                assert "personal integrations" in exc.value.message.lower()
            else:
                result = AssistantVersionService.apply_version_to_assistant(assistant=mock_assistant, version_number=1)
                assert result.version == mock_config.version_number

        if has_grants:
            uses_personal.assert_called_once_with(mock_config)


def _codeminion_config() -> CodeMinionConfig:
    return CodeMinionConfig(repositories=[{"url": "https://github.com/org/repo.git"}])


def _version_row(codeminion: CodeMinionConfig | None, **extra) -> AssistantConfiguration:
    return AssistantConfiguration(
        assistant_id="assistant-123",
        version_number=2,
        description="d",
        system_prompt="p",
        llm_model_type="gpt-4",
        codeminion=codeminion,
        created_by=CreatedByUser(id="test-user", username="testuser", name="Test User"),
        **extra,
    )


class TestVersioningCarriesCodeMinion:
    """The CodeMinion config is versioned and decides the type of a restored assistant."""

    @patch('codemie.service.assistant.assistant_version_service.AssistantConfiguration')
    def test_initial_version_stores_codeminion(self, mock_config_class, mock_assistant, mock_user):
        request = AssistantRequest(name="n", system_prompt="p", llm_model_type="gpt-4", codeminion=_codeminion_config())
        mock_config_class.return_value = MagicMock()

        AssistantVersionService.create_initial_version(assistant=mock_assistant, request=request, user=mock_user)

        assert mock_config_class.call_args[1]['codeminion'] == request.codeminion

    @patch('codemie.service.assistant.assistant_version_service.AssistantConfiguration')
    def test_new_version_stores_codeminion(self, mock_config_class, mock_assistant, mock_user):
        request = AssistantRequest(name="n", system_prompt="p", llm_model_type="gpt-4", codeminion=_codeminion_config())
        mock_config_class.get_current_version.return_value = None
        mock_config_class.return_value = MagicMock()
        mock_assistant.version_count = 1

        AssistantVersionService.create_new_version(assistant=mock_assistant, request=request, user=mock_user)

        assert mock_config_class.call_args[1]['codeminion'] == request.codeminion

    @patch('codemie.service.assistant.assistant_version_compare_service.AssistantConfiguration')
    def test_changing_only_codeminion_is_a_configuration_change(self, mock_config_class):
        mock_config_class.get_current_version.return_value = _version_row(_codeminion_config())
        changed = _codeminion_config()
        changed.setup_script = "make setup"
        request = AssistantRequest(name="n", system_prompt="p", llm_model_type="gpt-4", codeminion=changed)

        assert AssistantVersionCompareService.has_configuration_changes("assistant-123", request) is True

    def test_restoring_codeminion_version_onto_codemie_assistant(self):
        row = Assistant(name="n", description="d", system_prompt="p", llm_model_type="gpt-4")
        row.type = AssistantType.CODEMIE

        AssistantVersionService.update_assistant_config_fields(row, _version_row(_codeminion_config()))

        assert row.type == AssistantType.CODEMINION
        assert row.codeminion == _codeminion_config()

    def test_restoring_codemie_version_onto_codeminion_assistant(self):
        row = Assistant(name="n", description="d", system_prompt="p", llm_model_type="gpt-4")
        row.type = AssistantType.CODEMINION
        row.codeminion = _codeminion_config()

        AssistantVersionService.update_assistant_config_fields(row, _version_row(None))

        assert row.type == AssistantType.CODEMIE
        assert row.codeminion is None


class TestRollbackCannotListACodeMinion:
    """A restore that turns a public or marketplace-reviewed assistant into a CodeMinion is refused untouched."""

    @staticmethod
    def _stored(**fields) -> Assistant:
        row = Assistant(id="assistant-123", name="n", description="d", system_prompt="p", llm_model_type="gpt-4")
        row.type = AssistantType.CODEMIE
        row.version_count = 3
        for field, value in fields.items():
            setattr(row, field, value)
        return row

    @pytest.mark.parametrize(
        "listed",
        [{"is_global": True}, {"marketplace_status": "PENDING_REVIEW"}, {"marketplace_status": "APPROVED"}],
        ids=["public", "pending-review", "approved"],
    )
    @patch('codemie.service.assistant.assistant_version_service.AssistantConfiguration')
    @patch.object(AssistantVersionService, 'get_version')
    def test_refused_and_nothing_saved(self, mock_get_version, mock_config_class, listed, mock_user):
        row = self._stored(**listed)
        mock_get_version.return_value = _version_row(_codeminion_config())

        with patch.object(Assistant, "update") as row_update:
            with pytest.raises(ExtendedHTTPException) as exc_info:
                AssistantVersionService.rollback_to_version(assistant=row, target_version_number=1, user=mock_user)

        assert exc_info.value.code == 400
        assert exc_info.value.details == {"reason": "codeminion_not_publishable", "assistant_id": "assistant-123"}
        mock_config_class.assert_not_called()
        row_update.assert_not_called()
        assert row.type == AssistantType.CODEMIE
        assert row.codeminion is None
        assert row.version_count == 3

    @patch('codemie.service.assistant.assistant_version_service.AssistantConfiguration')
    @patch.object(AssistantVersionService, 'get_version')
    def test_private_never_published_assistant_may_be_restored_to_a_codeminion(
        self, mock_get_version, mock_config_class, mock_user
    ):
        row = self._stored()
        mock_get_version.return_value = _version_row(_codeminion_config())

        with patch.object(Assistant, "update"), patch.object(Assistant, "refresh_marketplace_columns_from_db"):
            AssistantVersionService.rollback_to_version(assistant=row, target_version_number=1, user=mock_user)

        assert row.type == AssistantType.CODEMINION


class TestRollbackChecksCodeMinionSettings:
    """Restoring a CodeMinion version runs the setting check for the restorer in the assistant's project."""

    @staticmethod
    def _stored() -> Assistant:
        row = Assistant(id="assistant-123", name="n", description="d", system_prompt="p", llm_model_type="gpt-4")
        row.type = AssistantType.CODEMINION
        row.codeminion = _codeminion_config()
        row.project = "p1"
        row.version_count = 3
        return row

    @patch('codemie.service.assistant.assistant_version_service.AssistantConfiguration')
    @patch.object(AssistantVersionService, 'get_version')
    def test_unusable_setting_is_refused_and_nothing_saved(self, mock_get_version, mock_config_class, mock_user):
        row = self._stored()
        restored = CodeMinionConfig(repositories=[{"url": "https://github.com/org/repo.git"}], integrations=["theirs"])
        mock_get_version.return_value = _version_row(restored)
        refusal = ExtendedHTTPException(code=422, message="codeminion.integrations[0]: unknown or unusable")

        with (
            patch("codemie.service.codeminions_chat.assistant_settings.get_session") as session,
            patch(
                "codemie.service.codeminions_chat.assistant_settings.check_codeminion_settings", side_effect=refusal
            ) as check,
            patch.object(Assistant, "update") as row_update,
            patch.object(Assistant, "refresh_marketplace_columns_from_db"),
        ):
            with pytest.raises(ExtendedHTTPException) as exc_info:
                AssistantVersionService.rollback_to_version(assistant=row, target_version_number=1, user=mock_user)

        assert exc_info.value.code == 422
        db = session.return_value.__enter__.return_value
        check.assert_called_once_with(db, restored, mock_user, "p1")
        mock_config_class.assert_not_called()
        row_update.assert_not_called()
        assert row.codeminion == _codeminion_config()
        assert row.version_count == 3

    @staticmethod
    def _git_setting(setting_id: str, url: str) -> Settings:
        return Settings(
            id=setting_id,
            user_id="test-user",
            project_name="p1",
            setting_type=SettingType.USER,
            credential_type=CredentialTypes.GIT,
            # The token is stored encrypted; the gateway prefix check builds the Api without reading it.
            credential_values=[CredentialValues(key="url", value=url), CredentialValues(key="token", value="stored")],
        )

    @patch('codemie.service.assistant.assistant_version_service.AssistantConfiguration')
    @patch.object(AssistantVersionService, 'get_version')
    def test_two_settings_at_one_gateway_address_are_refused_naming_both(
        self, mock_get_version, mock_config_class, mock_user
    ):
        row = self._stored()
        restored = CodeMinionConfig(
            repositories=[{"url": "https://github.com/org/repo.git"}], integrations=["gh-acme", "gh-other"]
        )
        mock_get_version.return_value = _version_row(restored)
        rows = [
            self._git_setting("gh-acme", "https://github.com/acme"),
            self._git_setting("gh-other", "https://github.com/other"),
        ]
        settings = "codemie.service.codeminions.assistant_settings"

        with (
            patch("codemie.service.codeminions_chat.assistant_settings.get_session") as session,
            patch(f"{settings}.load_user_by_id", return_value=MagicMock(user=mock_user)),
            patch(f"{settings}.setting_access_cause", return_value=None),
            patch.object(Assistant, "update") as row_update,
            patch.object(Assistant, "refresh_marketplace_columns_from_db"),
        ):
            session.return_value.__enter__.return_value.exec.return_value.all.return_value = rows
            with pytest.raises(ExtendedHTTPException) as exc_info:
                AssistantVersionService.rollback_to_version(assistant=row, target_version_number=1, user=mock_user)

        assert exc_info.value.code == 422
        assert "'gh-acme'" in exc_info.value.message and "'gh-other'" in exc_info.value.message
        assert "api.github.com/" in exc_info.value.message
        mock_config_class.assert_not_called()
        row_update.assert_not_called()


class TestRollbackKeepsPersonalCodeMinionSettingsOffASharedAssistant:
    """Restoring a version whose CodeMinion config names a personal setting onto a shared assistant is refused.

    The restored version is an AssistantConfiguration, which has no type: the ids are read off its config field.
    """

    @patch('codemie.service.assistant.assistant_version_service.AssistantConfiguration')
    @patch.object(AssistantVersionService, 'get_version')
    def test_personal_setting_is_refused_and_nothing_saved(self, mock_get_version, mock_config_class, mock_user):
        from codemie.service.assistant.assistant_share_service import AssistantShareService

        row = TestRollbackChecksCodeMinionSettings._stored()
        restored = CodeMinionConfig(repositories=[{"url": "https://github.com/org/repo.git"}], integrations=["mine"])
        mock_get_version.return_value = _version_row(restored)
        personal = TestRollbackChecksCodeMinionSettings._git_setting("mine", "https://github.com/acme")
        settings = "codemie.service.codeminions_chat.assistant_settings"

        with (
            patch(f"{settings}.get_session"),
            patch(f"{settings}.check_codeminion_settings"),
            patch.object(AssistantShareService, "has_named_grants", return_value=True),
            patch.object(Settings, "get_by_ids", return_value=[personal]) as get_by_ids,
            patch.object(Assistant, "update") as row_update,
        ):
            with pytest.raises(ExtendedHTTPException) as exc_info:
                AssistantVersionService.rollback_to_version(assistant=row, target_version_number=1, user=mock_user)

        assert exc_info.value.code == 400
        assert "personal integrations" in exc_info.value.message.lower()
        get_by_ids.assert_called_once_with(["mine"])
        mock_config_class.assert_not_called()
        row_update.assert_not_called()
        assert row.codeminion == _codeminion_config()


class TestVersioningCarriesCodeMinionPlugins:
    """Plugins ride along with the CodeMinion config through version copy and restore."""

    @staticmethod
    def _with_plugins() -> CodeMinionConfig:
        config = _codeminion_config()
        config.plugins = CodeMinionConfig(
            plugins=[{"marketplace": "https://example.com/org/market", "plugin": "p1"}]
        ).plugins
        return config

    def test_restore_copies_plugins_onto_the_assistant(self):
        row = Assistant(name="n", description="d", system_prompt="p", llm_model_type="gpt-4")
        row.type = AssistantType.CODEMIE

        AssistantVersionService.update_assistant_config_fields(row, _version_row(self._with_plugins()))

        assert row.codeminion.plugins == self._with_plugins().plugins
        assert len(row.codeminion.plugins) == 1

    @patch('codemie.service.assistant.assistant_version_service.AssistantConfiguration')
    def test_new_version_stores_plugins(self, mock_config_class, mock_assistant, mock_user):
        request = AssistantRequest(name="n", system_prompt="p", llm_model_type="gpt-4", codeminion=self._with_plugins())
        mock_config_class.get_current_version.return_value = None
        mock_config_class.return_value = MagicMock()
        mock_assistant.version_count = 1

        AssistantVersionService.create_new_version(assistant=mock_assistant, request=request, user=mock_user)

        assert mock_config_class.call_args[1]['codeminion'].plugins == self._with_plugins().plugins

    def test_stored_config_without_plugins_loads_with_the_empty_default(self):
        stored = {"repositories": [{"url": "https://github.com/org/repo.git"}]}

        assert CodeMinionConfig.model_validate(stored).plugins == []
