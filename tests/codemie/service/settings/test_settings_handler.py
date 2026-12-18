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

from types import SimpleNamespace

import pytest
from unittest.mock import MagicMock, PropertyMock, patch

from codemie.service.settings.settings_handler import (
    SettingsHandler,
    GlobalUserSettingsHandler,
    AssistantUserMappingSettingsHandler,
    BySettingIDSettingsHandler,
    GlobalAssistantSettingsHandler,
    AssistantSettingsHandler,
    DefaultSettingsHandler,
    UserSettingsHandler,
    ProjectSettingsHandler,
    build_settings_handlers,
)

from codemie.rest_api.models.usage.assistant_user_mapping import ToolConfig
from codemie.rest_api.security.workflow_context import (
    set_current_workflow_id,
)
from codemie.rest_api.models.settings import SettingType
from codemie.service.settings.base_settings import SearchFields
from codemie_tools.base.models import CredentialTypes


@pytest.fixture
def mock_handler():
    mock = MagicMock()
    mock.handle.return_value = "next_setting"
    return mock


class MockSettingsHandlerPass(SettingsHandler):
    def handle(*args, **kwargs):
        return super().handle(*args, **kwargs)


class MockSettingsHandler(SettingsHandler):
    def handle(*args, **kwargs):
        return "setting"


class TestSettingsHandler:
    def test_pipe(self):
        chain = MockSettingsHandlerPass() | MockSettingsHandler()

        result = chain.handle()
        assert result == "setting"


class TestAssistantUserMappingSettingsHandler:
    @patch("codemie.service.settings.settings_handler.search_assistant")
    @patch("codemie.rest_api.models.settings.Settings.get_by_fields")
    @patch('codemie.service.settings.settings_handler.assistant_user_mapping_service.get_mapping')
    @patch("codemie.service.settings.settings_handler.get_current_user")
    @patch("codemie.service.settings.settings_handler.user_can_access_setting", return_value=True)
    def test_handle_found(
        self, _mock_can_access, _mock_current_user, mock_mapping, mock_get_settings, mock_search_asst
    ):
        """Test when settings are found through the assistant-user mapping."""
        mock_search_asst.return_value = PropertyMock(is_global=False)
        mock_config = MagicMock()
        mock_config.integration_id = "test_integration_id"
        mock_mapping.tools_config = [mock_config]
        mock_mapping.return_value = mock_mapping

        mock_settings_instance = MagicMock()
        mock_get_settings.return_value = mock_settings_instance

        next_handler = MagicMock(spec=SettingsHandler)
        handler = AssistantUserMappingSettingsHandler()
        handler | next_handler

        search_fields = {SearchFields.USER_ID: "test_user_id", SearchFields.CREDENTIAL_TYPE: "test_credential_type"}
        assistant_id = "test_assistant_id"

        result = handler.handle(search_fields, assistant_id=assistant_id)

        mock_mapping.assert_called_once_with(assistant_id=assistant_id, user_id=search_fields[SearchFields.USER_ID])
        mock_get_settings.assert_called_once_with(
            {"id": "test_integration_id", "credential_type": search_fields[SearchFields.CREDENTIAL_TYPE]}
        )
        assert result == mock_settings_instance
        next_handler.handle.assert_not_called()

    @patch("codemie.service.settings.settings_handler.search_assistant")
    @patch("codemie.rest_api.models.settings.Settings.get_by_fields")
    @patch(
        'codemie.repository.assistants.assistant_user_mapping_repository.AssistantUserMappingRepositoryImpl.get_mapping'
    )
    def test_handle_not_found(self, mock_get_mapping, mock_get_settings, mock_search_asst):
        """Test when settings are not found and request is passed to next handler."""
        mock_search_asst.return_value = PropertyMock(is_global=False)
        mock_config = MagicMock()
        mock_config.integration_id = "test_integration_id"

        mapping = MagicMock()
        mapping.tools_config = [mock_config]
        mock_get_mapping.return_value = mapping

        mock_get_settings.return_value = None

        next_handler = MagicMock(spec=SettingsHandler)
        mock_next_result = MagicMock()
        next_handler.handle.return_value = mock_next_result
        handler = AssistantUserMappingSettingsHandler()
        handler | next_handler

        search_fields = {SearchFields.USER_ID: "test_user_id", SearchFields.CREDENTIAL_TYPE: "test_credential_type"}
        assistant_id = "test_assistant_id"

        result = handler.handle(search_fields, assistant_id)

        mock_get_settings.assert_called_once()
        next_handler.handle.assert_called_once_with(search_fields, assistant_id=assistant_id)
        assert result == mock_next_result

    def test_handle_no_assistant_id(self):
        """Test when no assistant_id is provided."""
        next_handler = MagicMock(spec=SettingsHandler)
        mock_next_result = MagicMock()
        next_handler.handle.return_value = mock_next_result
        handler = AssistantUserMappingSettingsHandler()
        handler | next_handler

        search_fields = {SearchFields.USER_ID: "test_user_id"}
        assistant_id = None

        result = handler.handle(search_fields, assistant_id=assistant_id)

        next_handler.handle.assert_called_once_with(search_fields, assistant_id=assistant_id)
        assert result == mock_next_result

    @patch("codemie.service.settings.settings_handler.search_assistant")
    @patch(
        'codemie.repository.assistants.assistant_user_mapping_repository.AssistantUserMappingRepositoryImpl.get_mapping'
    )
    def test_handle_no_mapping_found(self, mock_get_mapping, mock_search_asst):
        """Test when no mapping is found for the assistant-user pair."""
        mock_search_asst.return_value = PropertyMock(is_global=False)
        mock_get_mapping.return_value = None

        next_handler = MagicMock(spec=SettingsHandler)
        mock_next_result = MagicMock()
        next_handler.handle.return_value = mock_next_result
        handler = AssistantUserMappingSettingsHandler()
        handler | next_handler

        search_fields = {SearchFields.USER_ID: "test_user_id"}
        assistant_id = "test_assistant_id"

        result = handler.handle(search_fields, assistant_id=assistant_id)

        next_handler.handle.assert_called_once_with(search_fields, assistant_id=assistant_id)

        assert result == mock_next_result


class TestGlobalUserSettingsHandler:
    @patch("codemie.rest_api.models.settings.Settings.get_by_fields")
    def test_handle_found(self, mock_get_settings, mock_handler):
        mock_get_settings.return_value = "settings"
        search_fields = {
            SearchFields.PROJECT_NAME: "test-project",
            SearchFields.CREDENTIAL_TYPE: "jira",
            SearchFields.USER_ID: "test-user",
        }

        handler = GlobalUserSettingsHandler().set_next(mock_handler)
        result = handler.handle(search_fields)

        assert result == "settings"
        # PROJECT_NAME should be removed from search fields before calling get_by_fields
        mock_get_settings.assert_called_once_with(
            {
                SearchFields.CREDENTIAL_TYPE: "jira",
                SearchFields.USER_ID: "test-user",
                SearchFields.SETTING_TYPE: 'user',
                SearchFields.IS_GLOBAL: True,
            }
        )

    @patch("codemie.rest_api.models.settings.Settings.get_by_fields")
    def test_handle_not_found(self, mock_get_settings, mock_handler):
        mock_get_settings.return_value = None
        search_fields = {
            SearchFields.PROJECT_NAME: "test-project",
            SearchFields.CREDENTIAL_TYPE: "jira",
            SearchFields.USER_ID: "test-user",
        }

        handler = GlobalUserSettingsHandler().set_next(mock_handler)
        result = handler.handle(search_fields)

        assert result == "next_setting"


class TestBySettingIDSettingsHandler:
    @patch("codemie.service.settings.settings_handler.search_settings_by_id")
    def test_handle_found(self, mock_search_settings_by_id, mock_handler):
        mock_search_settings_by_id.return_value = "setting"
        handler = BySettingIDSettingsHandler().set_next(mock_handler)

        result = handler.handle(search_fields={"key": "val"}, setting_id="test_id")

        assert result == "setting"

    @patch("codemie.service.settings.settings_handler.search_settings_by_id")
    def test_handle_not_found(self, mock_search_settings_by_id, mock_handler):
        mock_search_settings_by_id.return_value = None
        handler = BySettingIDSettingsHandler().set_next(mock_handler)

        handler.handle(search_fields={"key": "val"}, setting_id="test_id")

        mock_handler.handle.assert_called_once_with({"key": "val"}, setting_id="test_id")


class TestGlobalAssistantSettingsHandler:
    @patch("codemie.service.settings.settings_handler.search_assistant_settings")
    @patch("codemie.service.settings.settings_handler.search_assistant")
    def test_handle_global_assistant_with_settings(
        self, mock_search_assistant, mock_search_assistant_settings, mock_handler
    ):
        """Test when assistant is global and has settings."""
        mock_assistant = MagicMock()
        mock_assistant.is_global = True
        mock_search_assistant.return_value = mock_assistant

        mock_assistant_setting = MagicMock()
        mock_search_assistant_settings.return_value = mock_assistant_setting

        handler = GlobalAssistantSettingsHandler().set_next(mock_handler)

        search_fields = {"key": "val"}
        assistant_id = "test_assistant_id"

        result = handler.handle(search_fields=search_fields, assistant_id=assistant_id)

        mock_search_assistant.assert_called_once_with(assistant_id)
        mock_search_assistant_settings.assert_called_once_with(mock_assistant, search_fields, None)
        assert result == mock_assistant_setting
        mock_handler.handle.assert_not_called()

    @patch("codemie.service.settings.settings_handler.search_assistant_settings")
    @patch("codemie.service.settings.settings_handler.search_assistant")
    def test_handle_global_assistant_no_settings(
        self, mock_search_assistant, mock_search_assistant_settings, mock_handler
    ):
        """Test when assistant is global but has no settings."""
        mock_assistant = MagicMock()
        mock_assistant.is_global = True
        mock_search_assistant.return_value = mock_assistant

        mock_search_assistant_settings.return_value = None

        handler = GlobalAssistantSettingsHandler().set_next(mock_handler)

        search_fields = {"key": "val"}
        assistant_id = "test_assistant_id"

        handler.handle(search_fields=search_fields, assistant_id=assistant_id)

        mock_search_assistant.assert_called_once_with(assistant_id)
        mock_search_assistant_settings.assert_called_once_with(mock_assistant, search_fields, None)
        mock_handler.handle.assert_called_once_with(search_fields, assistant_id=assistant_id)

    @patch("codemie.service.settings.settings_handler.search_assistant_settings")
    @patch("codemie.service.settings.settings_handler.search_assistant")
    def test_handle_non_global_assistant(self, mock_search_assistant, mock_search_assistant_settings, mock_handler):
        """Test when assistant is not global."""
        mock_assistant = MagicMock()
        mock_assistant.is_global = False
        mock_search_assistant.return_value = mock_assistant

        mock_assistant_setting = MagicMock()
        mock_search_assistant_settings.return_value = mock_assistant_setting

        handler = GlobalAssistantSettingsHandler().set_next(mock_handler)

        search_fields = {"key": "val"}
        assistant_id = "test_assistant_id"

        handler.handle(search_fields=search_fields, assistant_id=assistant_id)

        mock_search_assistant.assert_called_once_with(assistant_id)
        mock_search_assistant_settings.assert_called_once_with(mock_assistant, search_fields, None)
        mock_handler.handle.assert_called_once_with(search_fields, assistant_id=assistant_id)


def test_handlers_order():
    handlers = []
    current = build_settings_handlers()

    while current:
        handlers.append(current)
        current = current._next_handler

    assert len(handlers) == 8
    assert isinstance(handlers[0], AssistantUserMappingSettingsHandler)
    assert isinstance(handlers[1], BySettingIDSettingsHandler)
    assert isinstance(handlers[2], GlobalAssistantSettingsHandler)
    assert isinstance(handlers[3], AssistantSettingsHandler)
    assert isinstance(handlers[4], DefaultSettingsHandler)
    assert isinstance(handlers[5], UserSettingsHandler)
    assert isinstance(handlers[6], GlobalUserSettingsHandler)
    assert isinstance(handlers[7], ProjectSettingsHandler)


class TestAssistantUserMappingSettingsHandlerScope:
    """Scope resolution must match the mapping API and the MCP path: merge per slot."""

    @staticmethod
    def _search_fields():
        return {SearchFields.USER_ID: "test_user_id", SearchFields.CREDENTIAL_TYPE: "test_credential_type"}

    @staticmethod
    def _handler():
        handler = AssistantUserMappingSettingsHandler()
        handler | MagicMock(spec=SettingsHandler)
        return handler

    @patch("codemie.service.settings.settings_handler.search_assistant")
    @patch("codemie.service.settings.settings_handler.assistant_user_mapping_service.get_effective_tools_config")
    @patch("codemie.service.settings.settings_handler.assistant_user_mapping_service.get_mapping")
    def test_reads_assistant_scope_outside_a_workflow(self, mock_get_mapping, mock_effective, mock_search_asst):
        mock_search_asst.return_value = PropertyMock(is_global=False)
        mock_get_mapping.return_value = None

        self._handler().handle(self._search_fields(), assistant_id="test_assistant_id")

        mock_get_mapping.assert_called_once_with(assistant_id="test_assistant_id", user_id="test_user_id")
        mock_effective.assert_not_called()

    @patch("codemie.service.settings.settings_handler.search_assistant")
    @patch("codemie.rest_api.models.settings.Settings.get_by_fields")
    @patch("codemie.service.settings.settings_handler.assistant_user_mapping_service.get_effective_tools_config")
    def test_resolves_the_merged_view_inside_a_workflow(self, mock_effective, mock_get_settings, mock_search_asst):
        mock_search_asst.return_value = PropertyMock(is_global=False)
        mock_effective.return_value = ([ToolConfig(name="Git", integration_id="workflow_integration_id")], True)
        mock_get_settings.return_value = MagicMock()

        set_current_workflow_id("workflow-1")
        try:
            self._handler().handle(self._search_fields(), assistant_id="test_assistant_id")
        finally:
            set_current_workflow_id(None)

        mock_effective.assert_called_once_with(
            assistant_id="test_assistant_id", user_id="test_user_id", workflow_id="workflow-1"
        )
        mock_get_settings.assert_called_once_with(
            {"id": "workflow_integration_id", "credential_type": "test_credential_type"}
        )

    @patch("codemie.service.settings.settings_handler.search_assistant")
    @patch("codemie.rest_api.models.settings.Settings.get_by_fields")
    @patch("codemie.service.settings.settings_handler.assistant_user_mapping_service.get_effective_tools_config")
    def test_assistant_scoped_slot_survives_an_unrelated_workflow_row(
        self, mock_effective, mock_get_settings, mock_search_asst
    ):
        # A workflow row that overrides only one slot must not hide the slots the user selected
        # assistant-wide: the merged view keeps them, so the run and the panel agree.
        mock_search_asst.return_value = PropertyMock(is_global=False)
        mock_effective.return_value = (
            [
                ToolConfig(name="MCP:jira", integration_id="workflow_jira"),
                ToolConfig(name="Git", integration_id="assistant_git"),
            ],
            True,
        )
        mock_get_settings.side_effect = lambda fields: MagicMock() if fields["id"] == "assistant_git" else None

        set_current_workflow_id("workflow-1")
        try:
            result = self._handler().handle(self._search_fields(), assistant_id="test_assistant_id")
        finally:
            set_current_workflow_id(None)

        assert result is not None
        assert [call.args[0]["id"] for call in mock_get_settings.call_args_list] == [
            "workflow_jira",
            "assistant_git",
        ]


class TestAssistantUserMappingSettingsHandlerAccess:
    """A mapped integration is only honoured while the user may still use it (fail closed)."""

    @staticmethod
    def _search_fields():
        return {SearchFields.USER_ID: "test_user_id", SearchFields.CREDENTIAL_TYPE: "test_credential_type"}

    @staticmethod
    def _handler():
        handler = AssistantUserMappingSettingsHandler()
        next_handler = MagicMock(spec=SettingsHandler)
        next_handler.handle.return_value = "from_next_handler"
        handler | next_handler
        return handler, next_handler

    @patch("codemie.service.settings.settings_handler.search_assistant")
    @patch("codemie.rest_api.models.settings.Settings.get_by_fields")
    @patch("codemie.service.settings.settings_handler.assistant_user_mapping_service.get_mapping")
    @patch("codemie.service.settings.settings_handler.get_current_user")
    @patch("codemie.service.settings.settings_handler.user_can_access_setting")
    def test_skips_a_mapped_setting_the_user_may_no_longer_use(
        self, mock_can_access, mock_current_user, mock_get_mapping, mock_get_settings, mock_search_asst
    ):
        assistant = PropertyMock(is_global=False)
        assistant.project = "project-1"
        mock_search_asst.return_value = assistant
        mapping = MagicMock()
        mapping.tools_config = [MagicMock(integration_id="revoked-integration")]
        mock_get_mapping.return_value = mapping
        mock_get_settings.return_value = MagicMock()
        mock_current_user.return_value = MagicMock()
        mock_can_access.return_value = False

        handler, next_handler = self._handler()
        result = handler.handle(self._search_fields(), assistant_id="test_assistant_id")

        assert result == "from_next_handler"
        next_handler.handle.assert_called_once()

    @patch("codemie.service.settings.settings_handler.search_assistant")
    @patch("codemie.rest_api.models.settings.Settings.get_by_fields")
    @patch("codemie.service.settings.settings_handler.assistant_user_mapping_service.get_mapping")
    @patch("codemie.service.settings.settings_handler.get_current_user")
    def test_skips_the_mapping_without_a_user_in_context(
        self, mock_current_user, mock_get_mapping, mock_get_settings, mock_search_asst
    ):
        assistant = PropertyMock(is_global=False)
        assistant.project = "project-1"
        mock_search_asst.return_value = assistant
        mapping = MagicMock()
        mapping.tools_config = [MagicMock(integration_id="some-integration")]
        mock_get_mapping.return_value = mapping
        mock_get_settings.return_value = MagicMock()
        mock_current_user.return_value = None

        handler, next_handler = self._handler()
        result = handler.handle(self._search_fields(), assistant_id="test_assistant_id")

        assert result == "from_next_handler"

    @patch("codemie.service.settings.settings_handler.search_assistant")
    @patch("codemie.rest_api.models.settings.Settings.get_by_fields")
    @patch("codemie.service.settings.settings_handler.assistant_user_mapping_service.get_mapping")
    @patch("codemie.service.settings.settings_handler.get_current_user")
    @patch("codemie.service.settings.settings_handler.user_can_access_setting")
    def test_returns_a_mapped_setting_the_user_may_use(
        self, mock_can_access, mock_current_user, mock_get_mapping, mock_get_settings, mock_search_asst
    ):
        assistant = PropertyMock(is_global=True)
        assistant.project = "project-1"
        mock_search_asst.return_value = assistant
        mapping = MagicMock()
        mapping.tools_config = [MagicMock(integration_id="allowed-integration")]
        mock_get_mapping.return_value = mapping
        expected = MagicMock()
        mock_get_settings.return_value = expected
        mock_current_user.return_value = MagicMock()
        mock_can_access.return_value = True

        handler, next_handler = self._handler()
        result = handler.handle(self._search_fields(), assistant_id="test_assistant_id")

        assert result == expected
        next_handler.handle.assert_not_called()
        # The gate keys off the assistant's project and its marketplace flag, as on save.
        assert mock_can_access.call_args.args[2] == "project-1"
        assert mock_can_access.call_args.kwargs["marketplace"] is True


def _git_search_fields():
    return {SearchFields.USER_ID: "test_user_id", SearchFields.CREDENTIAL_TYPE: CredentialTypes.GIT}


def _assistant_pinning(**pins):
    """Assistant whose tools are pinned to integrations, e.g. ``_assistant_pinning(github="gh-id")``."""
    tools = [
        SimpleNamespace(name=name, settings=SimpleNamespace(id=setting_id, credential_type=CredentialTypes.GIT))
        for name, setting_id in pins.items()
    ]
    return SimpleNamespace(
        is_global=False, project="project-1", toolkits=[SimpleNamespace(toolkit="vcs", tools=tools, settings=None)]
    )


def _row(row_id):
    return SimpleNamespace(
        id=row_id, setting_type=SettingType.PROJECT, user_id=None, credential_type=CredentialTypes.GIT
    )


def _row_by_setting_id(setting_id):
    return _row(setting_id)


class _MappingScenario:
    """Runs the mapping handler on ``tools_config``; mapped rows resolve unless listed in missing or denied."""

    def __init__(self, tools_config, *, assistant=None, missing=(), denied=()):
        self.tools_config = tools_config
        self.assistant = assistant or _assistant_pinning()
        self.missing = set(missing)
        self.denied = set(denied)
        self.next_handler = MagicMock(spec=SettingsHandler)
        self.next_handler.handle.return_value = "from_next_handler"
        self.looked_up_ids = []

    def _get_by_fields(self, fields):
        self.looked_up_ids.append(fields["id"])
        return None if fields["id"] in self.missing else _row(fields["id"])

    def _can_access(self, setting, _user, _project, marketplace=False):
        return setting.id not in self.denied

    def run(self, **handle_kwargs):
        handler = AssistantUserMappingSettingsHandler()
        handler | self.next_handler
        with (
            patch("codemie.service.settings.settings_handler.search_assistant", return_value=self.assistant),
            patch("codemie.service.settings.settings_handler.assistant_user_mapping_service") as mapping_service,
            patch("codemie.service.settings.settings_handler.get_current_user", return_value=MagicMock()),
            patch("codemie.service.settings.settings_handler.user_can_access_setting", side_effect=self._can_access),
            patch("codemie.rest_api.models.settings.Settings.get_by_fields", side_effect=self._get_by_fields),
        ):
            mapping_service.get_mapping.return_value = MagicMock(tools_config=self.tools_config)
            return handler.handle(_git_search_fields(), assistant_id="assistant-1", **handle_kwargs)


GITHUB_ENTRY = ToolConfig(name="github", integration_id="gh-id")
GITLAB_ENTRY = ToolConfig(name="gitlab", integration_id="gl-id")


class TestAssistantUserMappingSettingsHandlerToolName:
    """The mapping entry saved under the requesting tool's name is the only Git entry it may use."""

    @pytest.mark.parametrize("entries", [[GITHUB_ENTRY, GITLAB_ENTRY], [GITLAB_ENTRY, GITHUB_ENTRY]])
    @pytest.mark.parametrize("tool_name, expected_id", [("github", "gh-id"), ("gitlab", "gl-id")])
    def test_each_git_tool_gets_its_own_row_in_both_orders(self, entries, tool_name, expected_id):
        scenario = _MappingScenario(entries)

        result = scenario.run(tool_name=tool_name)

        assert result.id == expected_id
        scenario.next_handler.handle.assert_not_called()

    def test_tool_without_own_entry_gets_no_answer_when_only_the_other_git_tool_is_mapped(self):
        scenario = _MappingScenario([GITLAB_ENTRY])

        result = scenario.run(tool_name="github")

        assert result == "from_next_handler"
        assert scenario.looked_up_ids == []

    def test_other_tool_still_gets_its_own_row_when_only_it_is_mapped(self):
        scenario = _MappingScenario([GITLAB_ENTRY])

        assert scenario.run(tool_name="gitlab").id == "gl-id"

    def test_tool_name_reaches_the_next_handler(self):
        scenario = _MappingScenario([GITLAB_ENTRY])

        scenario.run(tool_name="github")

        scenario.next_handler.handle.assert_called_once_with(
            _git_search_fields(), assistant_id="assistant-1", tool_name="github"
        )

    @pytest.mark.parametrize("failure", ["missing", "denied"])
    def test_unusable_own_entry_ends_the_answer_without_scanning_other_entries(self, failure):
        scenario = _MappingScenario([GITHUB_ENTRY, GITLAB_ENTRY], **{failure: {"gh-id"}})

        result = scenario.run(tool_name="github")

        assert result == "from_next_handler"
        assert scenario.looked_up_ids == ["gh-id"]

    def test_unusable_own_entry_of_the_other_tool_does_not_hide_this_tools_row(self):
        scenario = _MappingScenario([GITHUB_ENTRY, GITLAB_ENTRY], missing={"gh-id"})

        assert scenario.run(tool_name="gitlab").id == "gl-id"

    def test_own_entry_with_an_empty_integration_is_not_a_candidate(self):
        scenario = _MappingScenario([ToolConfig(name="github", integration_id=""), GITLAB_ENTRY], missing={""})

        result = scenario.run(tool_name="github")

        assert result == "from_next_handler"
        assert "gl-id" not in scenario.looked_up_ids

    def test_empty_own_slot_of_a_git_tool_ends_the_answer_even_with_a_generic_slot(self):
        entries = [ToolConfig(name="github", integration_id=""), ToolConfig(name="Git", integration_id="shared-id")]
        scenario = _MappingScenario(entries)

        result = scenario.run(tool_name="github")

        assert result == "from_next_handler"
        assert scenario.looked_up_ids == []

    def test_entries_without_an_integration_are_never_looked_up_in_the_fallback(self):
        entries = [ToolConfig(name="other", integration_id=""), ToolConfig(name="more", integration_id="more-id")]
        scenario = _MappingScenario(entries)

        assert scenario.run(tool_name="jira").id == "more-id"
        assert scenario.looked_up_ids == ["more-id"]

    def test_slot_names_match_case_insensitively(self):
        scenario = _MappingScenario([ToolConfig(name="GitLab", integration_id="gl-id"), GITHUB_ENTRY])

        assert scenario.run(tool_name="gitlab").id == "gl-id"
        assert scenario.run(tool_name="github").id == "gh-id"

    def test_fallback_to_a_differently_named_slot_is_logged_without_credentials(self):
        scenario = _MappingScenario([ToolConfig(name="Git", integration_id="shared-id")])

        with patch("codemie.service.settings.settings_handler.logger") as mock_logger:
            assert scenario.run(tool_name="github").id == "shared-id"

        message = mock_logger.warning.call_args.args[0]
        assert "github" in message and "shared-id" not in message

    def test_no_log_when_the_own_slot_answers(self):
        scenario = _MappingScenario([GITHUB_ENTRY])

        with patch("codemie.service.settings.settings_handler.logger") as mock_logger:
            assert scenario.run(tool_name="github").id == "gh-id"

        mock_logger.warning.assert_not_called()

    def test_no_log_without_a_tool_name(self):
        scenario = _MappingScenario([GITHUB_ENTRY])

        with patch("codemie.service.settings.settings_handler.logger") as mock_logger:
            assert scenario.run().id == "gh-id"

        mock_logger.warning.assert_not_called()

    def test_unusable_own_entry_of_a_non_git_tool_falls_back_to_the_first_usable_entry(self):
        entries = [
            ToolConfig(name="jira", integration_id="jira-id"),
            ToolConfig(name="other", integration_id="other-id"),
        ]
        scenario = _MappingScenario(entries, missing={"jira-id"})

        assert scenario.run(tool_name="jira").id == "other-id"

    def test_slot_named_git_still_serves_a_git_tool(self):
        scenario = _MappingScenario([ToolConfig(name="Git", integration_id="shared-id")])

        assert scenario.run(tool_name="github").id == "shared-id"

    def test_slot_named_git_is_used_but_the_other_git_tools_slot_is_never_looked_up(self):
        scenario = _MappingScenario([GITLAB_ENTRY, ToolConfig(name="Git", integration_id="shared-id")])

        result = scenario.run(tool_name="github")

        assert result.id == "shared-id"
        assert scenario.looked_up_ids == ["shared-id"]

    def test_without_tool_name_the_first_usable_entry_still_wins(self):
        scenario = _MappingScenario([GITLAB_ENTRY, GITHUB_ENTRY])

        assert scenario.run().id == "gl-id"

    def test_without_tool_name_an_unusable_first_entry_still_falls_to_the_next(self):
        scenario = _MappingScenario([GITLAB_ENTRY, GITHUB_ENTRY], missing={"gl-id"})

        assert scenario.run().id == "gh-id"


class TestAssistantScopedHandlersToolName:
    """Handlers 1, 3 and 4 forward the tool name; a pin of one Git tool is never read by the other."""

    @pytest.mark.parametrize(
        "name_kwargs, expected_kwargs", [({}, {}), ({"tool_name": "github"}, {"tool_name": "github"})]
    )
    @pytest.mark.parametrize(
        "handler_class", [AssistantUserMappingSettingsHandler, GlobalAssistantSettingsHandler, AssistantSettingsHandler]
    )
    @patch("codemie.service.settings.settings_handler.search_assistant_settings", return_value=None)
    @patch("codemie.service.settings.settings_handler.search_assistant")
    def test_forwards_tool_name_to_the_assistant_settings_lookup_only_when_given(
        self, mock_search_assistant, mock_lookup, handler_class, name_kwargs, expected_kwargs
    ):
        assistant = MagicMock(is_global=False)
        mock_search_assistant.return_value = assistant
        search_fields = {SearchFields.USER_ID: "test_user_id"}
        handler = handler_class().set_next(MagicMock(handle=MagicMock(return_value=None)))

        with patch("codemie.service.settings.settings_handler.assistant_user_mapping_service") as mapping_service:
            mapping_service.get_mapping.return_value = None
            handler.handle(search_fields, assistant_id="assistant-1", **name_kwargs)

        mock_lookup.assert_called_once_with(assistant, search_fields, None, **expected_kwargs)

    @patch("codemie.service.settings.settings_util.search_settings_by_id")
    @patch("codemie.service.settings.settings_handler.search_assistant")
    def test_tool_never_receives_the_pin_of_the_other_git_tool(self, mock_search_assistant, mock_by_id):
        mock_search_assistant.return_value = _assistant_pinning(github="gh-id")
        mock_by_id.side_effect = _row_by_setting_id
        handler = AssistantSettingsHandler().set_next(MagicMock(handle=MagicMock(return_value="from_next_handler")))

        gitlab_result = handler.handle(_git_search_fields(), assistant_id="assistant-1", tool_name="gitlab")
        github_result = handler.handle(_git_search_fields(), assistant_id="assistant-1", tool_name="github")

        assert gitlab_result == "from_next_handler"
        assert github_result.id == "gh-id"

    @patch("codemie.service.settings.settings_util.search_settings_by_id")
    @patch("codemie.service.settings.settings_handler.search_assistant")
    def test_global_assistant_pin_of_one_git_tool_is_not_served_to_the_other(self, mock_search_assistant, mock_by_id):
        assistant = _assistant_pinning(github="gh-id")
        assistant.is_global = True
        mock_search_assistant.return_value = assistant
        mock_by_id.side_effect = _row_by_setting_id
        handler = GlobalAssistantSettingsHandler().set_next(
            MagicMock(handle=MagicMock(return_value="from_next_handler"))
        )

        gitlab_result = handler.handle(_git_search_fields(), assistant_id="assistant-1", tool_name="gitlab")
        github_result = handler.handle(_git_search_fields(), assistant_id="assistant-1", tool_name="github")

        assert gitlab_result == "from_next_handler"
        assert github_result.id == "gh-id"

    @patch("codemie.service.settings.settings_util.search_settings_by_id")
    def test_global_assistant_pinned_to_github_leaves_gitlab_its_own_mapping(self, mock_by_id):
        assistant = _assistant_pinning(github="gh-id")
        assistant.is_global = True
        mock_by_id.side_effect = _row_by_setting_id
        scenario = _MappingScenario([GITHUB_ENTRY, GITLAB_ENTRY], assistant=assistant)

        assert scenario.run(tool_name="gitlab").id == "gl-id"

    @patch("codemie.service.settings.settings_util.search_settings_by_id")
    def test_global_assistant_pinned_to_github_still_defers_the_github_tool_to_the_pin(self, mock_by_id):
        assistant = _assistant_pinning(github="gh-id")
        assistant.is_global = True
        mock_by_id.side_effect = _row_by_setting_id
        scenario = _MappingScenario([GITHUB_ENTRY, GITLAB_ENTRY], assistant=assistant)

        assert scenario.run(tool_name="github") == "from_next_handler"
        assert scenario.looked_up_ids == []

    @patch("codemie.service.settings.settings_handler.search_settings_by_id", side_effect=_row_by_setting_id)
    def test_mapping_for_one_tool_does_not_override_the_explicit_integration_of_the_other(self, _mock_by_id):
        scenario = _MappingScenario([GITHUB_ENTRY])
        by_setting_id = BySettingIDSettingsHandler()
        by_setting_id.set_next(MagicMock(handle=MagicMock(return_value="end_of_chain")))
        scenario.next_handler = by_setting_id

        gitlab_result = scenario.run(tool_name="gitlab", setting_id="gl-id")

        assert gitlab_result.id == "gl-id"
        assert scenario.looked_up_ids == []

    @patch("codemie.service.settings.settings_util.search_settings_by_id", side_effect=_row_by_setting_id)
    def test_mapped_tool_and_pinned_tool_each_resolve_their_own_integration(self, _mock_by_id):
        scenario = _MappingScenario([GITHUB_ENTRY], assistant=_assistant_pinning(gitlab="gl-id"))

        assert scenario.run(tool_name="github").id == "gh-id"
        assert scenario.run(tool_name="gitlab") == "from_next_handler"
