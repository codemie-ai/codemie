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

"""Smart ON credential scope: only the tools the author selected resolve credentials through the assistant.

A tool the author did not select (an unselected lookup tool, a feature-flag tool or a skill tool) must never
pick up the author's pinned integration on a shared (global) assistant. These tests pin the three links of
that guarantee: the set of author picks, its use in `get_core_tools`, and the settings handler chain it relies on.
"""

from unittest.mock import MagicMock, Mock, patch

from codemie_tools.base.models import CredentialTypes, Tool, ToolKit, ToolSet
from langchain_core.tools import BaseTool

from codemie.rest_api.models.assistant import Assistant, Context, ContextType, ToolDetails, ToolKitDetails
from codemie.rest_api.models.settings import SettingsBase, SettingType
from codemie.service.settings.base_settings import SearchFields
from codemie.service.settings.settings import SettingsService, _require_invoking_user_access
from codemie.service.tools.smart_toolkit_universe import author_selected_tool_keys
from codemie.service.tools.toolkit_service import ToolkitService

TOOLKIT = "azure_devops_wiki"
PICKED = "get_wiki"
NOT_PICKED = "delete_page_by_path"
AUTHOR_SETTING_ID = "author-ado"
USER_SETTING_ID = "user-ado"


def _setting(setting_id: str, user_id: str = "author") -> SettingsBase:
    return SettingsBase(
        id=setting_id,
        project_name="p",
        credential_type=CredentialTypes.AZURE_DEVOPS,
        setting_type=SettingType.USER,
        user_id=user_id,
    )


def _author_toolkit() -> ToolKitDetails:
    return ToolKitDetails(
        toolkit=TOOLKIT,
        tools=[ToolDetails(name=PICKED, settings=_setting(AUTHOR_SETTING_ID))],
    )


def _universe() -> list[ToolKit]:
    """Smart ON universe: the author's pick plus a write tool of the same credential type they did not pick."""
    return [
        ToolKitDetails(toolkit=TOOLKIT, tools=[ToolDetails(name=PICKED, settings=_setting(AUTHOR_SETTING_ID))]),
        ToolKit(toolkit=TOOLKIT, tools=[Tool(name=NOT_PICKED, label=NOT_PICKED, description=NOT_PICKED)]),
    ]


class TestAuthorSelectedToolKeys:
    def test_collects_every_toolkit_and_tool_pair_the_author_selected(self):
        assistant = MagicMock(spec=Assistant)
        assistant.toolkits = [
            ToolKitDetails(toolkit="a", tools=[ToolDetails(name="t1"), ToolDetails(name="t2")]),
            ToolKitDetails(toolkit="b", tools=[ToolDetails(name="t1")]),
        ]

        assert author_selected_tool_keys(assistant) == {("a", "t1"), ("a", "t2"), ("b", "t1")}

    def test_same_tool_name_in_another_toolkit_is_not_a_pick(self):
        assistant = MagicMock(spec=Assistant)
        assistant.toolkits = [ToolKitDetails(toolkit="a", tools=[ToolDetails(name="t1")])]

        assert ("b", "t1") not in author_selected_tool_keys(assistant)

    def test_no_toolkits_gives_no_picks(self):
        assistant = MagicMock(spec=Assistant)
        assistant.toolkits = None

        assert author_selected_tool_keys(assistant) == set()


class TestGetCoreToolsCredentialScope:
    """`get_core_tools` -> real `_initialize_tool` -> `SettingsService.get_config`: which assistant id is handed over."""

    @staticmethod
    def _resolve(author_tool_keys):
        definition = Mock(settings_config=True, config_class=Mock(), tool_class=Mock(return_value=Mock(spec=BaseTool)))
        definition.name = "tool"
        toolkit = Mock()
        toolkit.get_definition.return_value = Mock(settings_config=True)

        with (
            patch("codemie.service.tools.tool_metadata_service.toolkit_provider") as provider,
            patch("codemie.service.settings.settings.SettingsService") as settings_service,
        ):
            provider.get_tool.return_value = definition
            provider.get_toolkit.return_value = toolkit
            settings_service.get_config.return_value = Mock()

            ToolkitService.get_core_tools(
                assistant_toolkits=_universe(),
                user_id="other-user",
                project_name="p",
                assistant_id="global-assistant",
                tools_config=None,
                author_tool_keys=author_tool_keys,
            )

        return settings_service.get_config.call_args_list

    @staticmethod
    def _assistant_ids(calls):
        return [call.kwargs["assistant_id"] for call in calls]

    def test_unselected_tool_resolves_without_the_assistant(self):
        calls = self._resolve({(TOOLKIT, PICKED)})

        # The author's pick keeps the assistant; the write tool they did not pick does not.
        assert self._assistant_ids(calls) == ["global-assistant", None]

    def test_every_tool_keeps_the_assistant_when_selection_is_manual(self):
        calls = self._resolve(None)

        assert self._assistant_ids(calls) == ["global-assistant", "global-assistant"]

    def test_empty_pick_set_strips_the_assistant_from_every_tool(self):
        calls = self._resolve(set())

        assert self._assistant_ids(calls) == [None, None]


class TestSettingsChainOnGlobalAssistant:
    """The premise of the guarantee: with the assistant id, the author's pin wins; without it, the user's own does."""

    @staticmethod
    def _search_fields():
        return {
            SearchFields.CREDENTIAL_TYPE: CredentialTypes.AZURE_DEVOPS,
            SearchFields.PROJECT_NAME: "p",
            SearchFields.USER_ID: "other-user",
        }

    def _retrieve(self, assistant_id):
        assistant = MagicMock(spec=Assistant)
        assistant.id = "global-assistant"
        assistant.is_global = True
        assistant.project = "p"
        assistant.toolkits = [_author_toolkit()]

        author_setting = _setting(AUTHOR_SETTING_ID)
        user_setting = _setting(USER_SETTING_ID, "other-user")

        def get_by_fields(fields):
            return user_setting if fields.get(SearchFields.USER_ID) == "other-user" else None

        with (
            patch("codemie.service.settings.settings_handler.search_assistant", return_value=assistant),
            patch("codemie.service.settings.settings_util.search_settings_by_id", return_value=author_setting),
            patch("codemie.service.settings.settings_handler.search_settings_by_id", return_value=author_setting),
            patch(
                "codemie.service.settings.settings_handler.assistant_user_mapping_service.get_mapping",
                return_value=None,
            ),
            patch("codemie.service.settings.settings_handler.Settings.get_by_fields", side_effect=get_by_fields),
            patch.object(SettingsService, "_decrypt_credentials"),
        ):
            return SettingsService.retrieve_setting(self._search_fields(), assistant_id=assistant_id)

    def test_with_the_assistant_the_authors_pinned_setting_is_returned(self):
        assert self._retrieve("global-assistant").id == AUTHOR_SETTING_ID

    def test_without_the_assistant_the_invoking_users_own_setting_is_returned(self):
        assert self._retrieve(None).id == USER_SETTING_ID


class TestGitToolsCredentialScope:
    """Smart ON adds Git tools without a manual GIT toolkit; only the author's own picks may use the assistant."""

    @staticmethod
    def _git_tool(name: str) -> Mock:
        tool = MagicMock(spec=BaseTool)
        tool.name = name
        tool.metadata = None
        return tool

    @staticmethod
    def _assistant(picked: list[str] | None) -> MagicMock:
        assistant = MagicMock(spec=Assistant)
        assistant.id = "global-assistant"
        assistant.project = "p"
        assistant.toolkits = (
            [ToolKitDetails(toolkit=ToolSet.GIT, tools=[ToolDetails(name=name) for name in picked])]
            if picked is not None
            else []
        )
        return assistant

    def _add(self, assistant, smart: bool, user_has_git_creds: bool = True):
        context = MagicMock(spec=Context)
        context.context_type = ContextType.CODE
        tools: list = []
        built_for: list = []
        access_required: list = []

        def build(**kwargs):
            built_for.append(kwargs["assistant_id"])
            access_required.append(_require_invoking_user_access.get())
            if kwargs["assistant_id"] is None and not user_has_git_creds:
                raise ValueError("Token is required for gitlab authentication")
            return [self._git_tool("git_read"), self._git_tool("git_write")]

        with (
            patch.object(ToolkitService, "_get_code_fields", return_value=Mock()),
            patch("codemie.service.tools.toolkit_service.ToolkitSettingService") as settings,
        ):
            settings.get_git_tools_with_creds.side_effect = build
            ToolkitService._add_git_related_tools(
                tools=tools,
                context=context,
                assistant=assistant,
                user_id="other-user",
                request_uuid="uuid",
                llm_model="gpt-4",
                smart_tool_selection_enabled=smart,
            )
        self.access_required = access_required
        return [tool.name for tool in tools], built_for

    def test_smart_on_without_a_git_pick_adds_every_git_tool_on_the_users_credentials(self):
        names, built_for = self._add(self._assistant(None), smart=True)

        assert names == ["git_read", "git_write"]
        assert built_for == [None]

    def test_smart_on_splits_author_picks_from_the_rest(self):
        names, built_for = self._add(self._assistant(["git_read"]), smart=True)

        # The pick comes from the assistant build; the unpicked write tool from the user-only build.
        assert names == ["git_read", "git_write"]
        assert built_for == ["global-assistant", None]

    def test_smart_on_requires_user_access_to_project_credentials_only_for_unpicked_git_tools(self):
        self._add(self._assistant(["git_read"]), smart=True)
        # the author's pick is built first with the assistant, the unpicked build second without it
        assert self.access_required == [False, True]

    def test_smart_on_never_lends_the_assistant_to_an_unpicked_git_tool(self):
        names, built_for = self._add(self._assistant(["git_read"]), smart=True)

        assert names.count("git_write") == 1
        assert built_for.count("global-assistant") == 1

    def test_manual_selection_still_requires_the_git_toolkit(self):
        names, built_for = self._add(self._assistant(None), smart=False)

        assert names == []
        assert built_for == []

    def test_manual_selection_keeps_the_assistant_and_the_authors_picks(self):
        names, built_for = self._add(self._assistant(["git_read"]), smart=False)

        assert names == ["git_read"]
        assert built_for == ["global-assistant"]

    def test_smart_on_without_user_git_credentials_skips_the_unpicked_tools_instead_of_failing(self):
        names, built_for = self._add(self._assistant(None), smart=True, user_has_git_creds=False)

        assert names == []
        assert built_for == [None]

    def test_smart_on_without_user_git_credentials_keeps_the_authors_picks(self):
        names, built_for = self._add(self._assistant(["git_read"]), smart=True, user_has_git_creds=False)

        assert names == ["git_read"]
        assert built_for == ["global-assistant", None]


class TestInvokingUserAccessToProjectCredentials:
    """A tool the author did not choose may fall back to the project's credential only for a user who can reach it."""

    @staticmethod
    def _project_setting() -> SettingsBase:
        return SettingsBase(
            id="project-ado",
            project_name="p",
            credential_type=CredentialTypes.AZURE_DEVOPS,
            setting_type=SettingType.PROJECT,
        )

    def _retrieve(self, user, scoped: bool):
        search_fields = {
            SearchFields.CREDENTIAL_TYPE: CredentialTypes.AZURE_DEVOPS,
            SearchFields.PROJECT_NAME: "p",
            SearchFields.USER_ID: "outsider",
        }
        with (
            patch(
                "codemie.service.settings.settings_handler.Settings.get_by_fields",
                side_effect=lambda f: self._project_setting()
                if f.get(SearchFields.SETTING_TYPE) == "project"
                else None,
            ),
            patch("codemie.service.settings.settings.get_current_user", return_value=user),
            patch.object(SettingsService, "_decrypt_credentials"),
        ):
            if scoped:
                with SettingsService.require_invoking_user_access():
                    return SettingsService.retrieve_setting(search_fields, assistant_id=None)
            return SettingsService.retrieve_setting(search_fields, assistant_id=None)

    @staticmethod
    def _user(projects: list[str]) -> MagicMock:
        user = MagicMock()
        user.id = "outsider"
        user.has_access_to_application.side_effect = lambda name: name in projects
        return user

    def test_user_outside_the_project_gets_no_project_credential(self):
        assert self._retrieve(self._user([]), scoped=True) is None

    def test_member_of_the_project_gets_its_credential(self):
        assert self._retrieve(self._user(["p"]), scoped=True).id == "project-ado"

    def test_no_user_in_context_fails_closed(self):
        assert self._retrieve(None, scoped=True) is None

    def test_without_the_scope_the_lookup_is_unchanged(self):
        assert self._retrieve(self._user([]), scoped=False).id == "project-ado"

    def test_scope_is_released_after_the_block(self):
        self._retrieve(self._user([]), scoped=True)
        assert self._retrieve(self._user([]), scoped=False).id == "project-ado"
