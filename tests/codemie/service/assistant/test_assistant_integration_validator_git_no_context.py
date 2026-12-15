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

"""
Unit tests for the save-time validator rule that flags a Git toolkit with no CODE
context and no selected integration (EPMCDME-14345, AC12-AC15).

These tests use real `AssistantRequest`/`ToolKitDetails`/`ToolDetails` objects (not mocks)
because the rule under test inspects `model_fields_set` on the request and reads real
`toolkit.settings` / `tool.settings` attributes.
"""

from unittest.mock import Mock, patch

import pytest

from codemie.rest_api.models.assistant import (
    AssistantRequest,
    Context,
    ContextType,
    SettingsConfigLevel,
    ToolDetails,
    ToolKitDetails,
)
from codemie.rest_api.models.settings import SettingsBase
from codemie.rest_api.security.user import User
from codemie.service.assistant.assistant_integration_validator import AssistantIntegrationValidator
from codemie.service.assistant.credential_validator import ValidationResult
from codemie_tools.base.models import CredentialTypes


def _settings(alias="github-integration"):
    return SettingsBase(
        id="settings-1",
        project_name="test-project",
        credential_type=CredentialTypes.GIT,
        alias=alias,
    )


@pytest.fixture
def mock_user():
    user = Mock(spec=User)
    user.id = "test-user-id"
    user.name = "Test User"
    return user


def _git_toolkit(tool_names, toolkit_settings=None, tool_settings_by_name=None):
    """Build a real, non-external Git ToolSet toolkit with the given tools."""
    tool_settings_by_name = tool_settings_by_name or {}
    tools = [ToolDetails(name=name, settings=tool_settings_by_name.get(name)) for name in tool_names]
    return ToolKitDetails(toolkit="Git", tools=tools, is_external=False, settings=toolkit_settings)


def _request(*, context, toolkits):
    """Build a real, fully-specified AssistantRequest."""
    return AssistantRequest(
        name="Test Assistant",
        system_prompt="Test prompt",
        llm_model_type="gpt-4",
        project="test-project",
        context=context,
        toolkits=toolkits,
        assistant_ids=[],
    )


_BASE_PAYLOAD = {
    "name": "Test Assistant",
    "system_prompt": "Test prompt",
    "llm_model_type": "gpt-4",
    "project": "test-project",
    "assistant_ids": [],
}

_GIT_TOOLKIT_PAYLOAD = {"toolkit": "Git", "is_external": False, "tools": [{"name": "list_branches"}]}


def _partial_request(**fields):
    """Parse a real partial-update payload: fields absent from `fields` are omitted from the dict,
    so pydantic leaves them out of model_fields_set exactly as it would for an HTTP request body."""
    return AssistantRequest.model_validate({**_BASE_PAYLOAD, **fields})


class TestGitWithoutContextMissing:
    """Tests for AssistantIntegrationValidator._git_without_context_missing and its
    wiring into validate_integrations."""

    # ------------------------------------------------------------------
    # AC12 - flag case
    # ------------------------------------------------------------------

    @patch("codemie.service.assistant.assistant_integration_validator.CredentialValidator")
    def test_flags_git_toolkit_with_no_context_and_no_integration(self, mock_validator, mock_user):
        # Isolate the new rule: the existing credential check reports everything valid.
        mock_validator.validate_tool_credentials.return_value = ValidationResult(is_valid=True)

        toolkit = _git_toolkit(["list_branches", "create_pull_request"])
        request = _request(context=[], toolkits=[toolkit])

        result = AssistantIntegrationValidator.validate_integrations(
            assistant_request=request,
            user=mock_user,
            project_name="test-project",
        )

        assert result.has_missing_integrations is True
        git_groups = [g for g in result.missing_by_credential_type if g.credential_type == "Git"]
        assert len(git_groups) == 1
        flagged_tool_names = {t.tool for t in git_groups[0].missing_tools}
        assert flagged_tool_names == {"list_branches", "create_pull_request"}
        for missing_tool in git_groups[0].missing_tools:
            assert missing_tool.toolkit == "Git"
            assert missing_tool.credential_type == "Git"
            assert missing_tool.settings_config_level == SettingsConfigLevel.TOOLKIT

    @patch("codemie.service.assistant.assistant_integration_validator.CredentialValidator")
    def test_flags_git_toolkit_with_non_code_context_only(self, mock_validator, mock_user):
        """A knowledge_base context does not satisfy the CODE-context exemption."""
        mock_validator.validate_tool_credentials.return_value = ValidationResult(is_valid=True)

        toolkit = _git_toolkit(["list_branches"])
        request = _request(
            context=[Context(context_type=ContextType.KNOWLEDGE_BASE, name="kb-1")],
            toolkits=[toolkit],
        )

        result = AssistantIntegrationValidator.validate_integrations(
            assistant_request=request,
            user=mock_user,
            project_name="test-project",
        )

        assert result.has_missing_integrations is True
        git_groups = [g for g in result.missing_by_credential_type if g.credential_type == "Git"]
        assert len(git_groups) == 1
        assert git_groups[0].missing_tools[0].tool == "list_branches"

    # ------------------------------------------------------------------
    # AC13 - no flag: CODE context, toolkit settings, or tool settings
    # ------------------------------------------------------------------

    @patch("codemie.service.assistant.assistant_integration_validator.CredentialValidator")
    def test_no_flag_when_code_context_present(self, mock_validator, mock_user):
        mock_validator.validate_tool_credentials.return_value = ValidationResult(is_valid=True)

        toolkit = _git_toolkit(["list_branches"])
        request = _request(
            context=[Context(context_type=ContextType.CODE, name="repo-1")],
            toolkits=[toolkit],
        )

        result = AssistantIntegrationValidator.validate_integrations(
            assistant_request=request,
            user=mock_user,
            project_name="test-project",
        )

        assert result.has_missing_integrations is False
        assert result.missing_by_credential_type == []

    @patch("codemie.service.assistant.assistant_integration_validator.CredentialValidator")
    def test_no_flag_when_toolkit_settings_present(self, mock_validator, mock_user):
        mock_validator.validate_tool_credentials.return_value = ValidationResult(is_valid=True)

        toolkit_settings = _settings()
        toolkit = _git_toolkit(["list_branches"], toolkit_settings=toolkit_settings)
        request = _request(context=[], toolkits=[toolkit])

        result = AssistantIntegrationValidator.validate_integrations(
            assistant_request=request,
            user=mock_user,
            project_name="test-project",
        )

        assert result.has_missing_integrations is False
        assert result.missing_by_credential_type == []

    @patch("codemie.service.assistant.assistant_integration_validator.CredentialValidator")
    def test_no_flag_when_any_tool_settings_present(self, mock_validator, mock_user):
        mock_validator.validate_tool_credentials.return_value = ValidationResult(is_valid=True)

        tool_settings = _settings()
        toolkit = _git_toolkit(
            ["list_branches", "create_pull_request"],
            tool_settings_by_name={"create_pull_request": tool_settings},
        )
        request = _request(context=[], toolkits=[toolkit])

        result = AssistantIntegrationValidator.validate_integrations(
            assistant_request=request,
            user=mock_user,
            project_name="test-project",
        )

        assert result.has_missing_integrations is False
        assert result.missing_by_credential_type == []

    # ------------------------------------------------------------------
    # AC14 - partial-update guard: context or toolkits omitted from model_fields_set
    # ------------------------------------------------------------------

    @patch("codemie.service.assistant.assistant_integration_validator.CredentialValidator")
    def test_no_flag_when_context_omitted_from_partial_payload(self, mock_validator, mock_user):
        mock_validator.validate_tool_credentials.return_value = ValidationResult(is_valid=True)

        # A real partial payload: a Git toolkit with no integration, and no "context" key at all.
        request = _partial_request(toolkits=[_GIT_TOOLKIT_PAYLOAD])
        assert "context" not in request.model_fields_set
        assert "toolkits" in request.model_fields_set
        assert request.context == [] and request.toolkits[0].toolkit == "Git"

        result = AssistantIntegrationValidator.validate_integrations(
            assistant_request=request,
            user=mock_user,
            project_name="test-project",
        )

        assert result.has_missing_integrations is False
        assert result.missing_by_credential_type == []

    @patch("codemie.service.assistant.assistant_integration_validator.CredentialValidator")
    def test_no_flag_when_toolkits_omitted_from_partial_payload(self, mock_validator, mock_user):
        mock_validator.validate_tool_credentials.return_value = ValidationResult(is_valid=True)

        # A real partial payload: a non-CODE context, and no "toolkits" key at all.
        request = _partial_request(context=[{"context_type": "knowledge_base", "name": "kb"}])
        assert "toolkits" not in request.model_fields_set
        assert "context" in request.model_fields_set

        result = AssistantIntegrationValidator.validate_integrations(
            assistant_request=request,
            user=mock_user,
            project_name="test-project",
        )

        assert result.has_missing_integrations is False
        assert result.missing_by_credential_type == []

    @patch("codemie.service.assistant.assistant_integration_validator.CredentialValidator")
    def test_full_payload_with_both_fields_flags(self, mock_validator, mock_user):
        """Control for the partial cases: the same payload with an explicit empty context is flagged."""
        mock_validator.validate_tool_credentials.return_value = ValidationResult(is_valid=True)

        request = _partial_request(context=[], toolkits=[_GIT_TOOLKIT_PAYLOAD])

        result = AssistantIntegrationValidator.validate_integrations(
            assistant_request=request,
            user=mock_user,
            project_name="test-project",
        )

        assert result.has_missing_integrations is True

    # ------------------------------------------------------------------
    # AC15 - de-dup with the existing credential check; existing tests unaffected
    # ------------------------------------------------------------------

    @patch("codemie.service.assistant.assistant_integration_validator.CredentialValidator")
    def test_dedups_with_existing_credential_check(self, mock_validator, mock_user):
        """When the existing credential check already flags the same (toolkit, tool) as
        missing Git credentials, main's grouping de-duplication keeps a single entry per
        tool rather than double-counting."""
        mock_validator.validate_tool_credentials.return_value = ValidationResult(is_valid=False, credential_type="Git")

        toolkit = _git_toolkit(["list_branches"])
        request = _request(context=[], toolkits=[toolkit])

        result = AssistantIntegrationValidator.validate_integrations(
            assistant_request=request,
            user=mock_user,
            project_name="test-project",
        )

        assert result.has_missing_integrations is True
        git_groups = [g for g in result.missing_by_credential_type if g.credential_type == "Git"]
        assert len(git_groups) == 1
        assert len(git_groups[0].missing_tools) == 1
        assert git_groups[0].missing_tools[0].tool == "list_branches"


class TestRouterSkipIntegrationValidation:
    """AC12: the router returns the missing-integrations response for the flagged request,
    and lets it through to save when skip_integration_validation=True."""

    @patch("codemie.service.assistant.assistant_integration_validator.CredentialValidator")
    def test_flagged_request_blocks_without_skip(self, mock_validator, mock_user):
        from codemie.rest_api.routers.assistant.management import _validate_integrations_or_response

        mock_validator.validate_tool_credentials.return_value = ValidationResult(is_valid=True)
        request = _request(context=[], toolkits=[_git_toolkit(["list_branches"])])

        response = _validate_integrations_or_response(request, mock_user)

        assert response is not None
        assert response.assistant_id is None
        assert response.validation.has_missing_integrations is True

    @patch("codemie.service.assistant.assistant_integration_validator.CredentialValidator")
    def test_flagged_request_saves_with_skip(self, mock_validator, mock_user):
        from codemie.rest_api.routers.assistant.management import _validate_integrations_or_response

        mock_validator.validate_tool_credentials.return_value = ValidationResult(is_valid=True)
        request = _request(context=[], toolkits=[_git_toolkit(["list_branches"])])
        request.skip_integration_validation = True

        assert _validate_integrations_or_response(request, mock_user) is None
