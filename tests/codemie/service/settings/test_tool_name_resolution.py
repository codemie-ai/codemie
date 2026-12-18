# Copyright 2026 EPAM Systems, Inc. ("EPAM")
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

"""EPMCDME-9907: the optional ``tool_name`` keyword and the name-aware resolution it drives.

``tool_name`` is a plain optional keyword. It reaches ``retrieve_setting`` (and the handler chain behind
it) only when the caller supplied it; callers that omit it hit the same fixed-signature stubs and handlers as
before.

Second half of the file: resolution through the REAL ``SettingsService.get_config``, the real handler
chain and the real ``ToolkitService._initialize_tool``, with only the database boundary replaced (an in-memory
store behind ``Settings.get_by_fields``, the stored-assistant lookup, the user mapping and the current user)."""

from contextlib import ExitStack, contextmanager
from types import SimpleNamespace
from unittest.mock import MagicMock, Mock, patch

import pytest

from codemie.core.models import ToolConfig
from codemie.rest_api.models.assistant import Tool, ToolDetails, ToolKitDetails
from codemie.rest_api.models.settings import CredentialValues, Settings, SettingType
from codemie.service.settings import settings_handler
from codemie.service.settings.base_settings import SearchFields
from codemie.service.settings.settings import SettingsService
from codemie.service.settings.settings_handler import AssistantSettingsHandler, SettingsHandler, build_settings_handlers
from codemie.service.tools.tool_metadata_service import ToolMetadataService
from codemie.service.tools.toolkit_service import ToolkitService
from codemie_tools.base.models import CredentialTypes
from codemie_tools.core.project_management.jira.models import JiraConfig
from codemie_tools.core.vcs.github.models import GithubConfig
from codemie_tools.core.vcs.gitlab.models import GitlabConfig


def _recording_retrieve(calls, oauth_setting=None, pat_setting=None):
    """Fake retrieve_setting that records the keyword arguments it was called with."""

    def _retrieve(cls, search_fields, assistant_id=None, setting_id=None, **kwargs):
        calls.append(kwargs)
        if search_fields.get(SearchFields.CREDENTIAL_VALUES_VALUE) == "oauth":
            return oauth_setting
        return pat_setting

    return classmethod(_retrieve)


def test_get_config_forwards_tool_name_on_oauth_pre_lookup_and_pat_lookup(monkeypatch):
    calls = []
    monkeypatch.setattr(SettingsService, "retrieve_setting", _recording_retrieve(calls, pat_setting=None))

    SettingsService.get_config(GitlabConfig, user_id="u1", project_name="p", tool_name="gitlab")

    # OAuth pre-lookup, PAT lookup (the repo-root retry is skipped: no repo link)
    assert calls == [{"tool_name": "gitlab"}, {"tool_name": "gitlab"}]


def test_get_config_forwards_tool_name_on_repo_root_retry(monkeypatch):
    calls = []
    monkeypatch.setattr(SettingsService, "retrieve_setting", _recording_retrieve(calls, pat_setting=None))

    SettingsService.get_config(
        GitlabConfig, user_id="u1", project_name="p", repo_link="https://git.epam.com/group/repo", tool_name="gitlab"
    )

    # OAuth pre-lookup, PAT lookup by full link, second-chance lookup by root domain
    assert calls == [{"tool_name": "gitlab"}] * 3


def test_lookup_setting_forwards_tool_name(monkeypatch):
    calls = []
    monkeypatch.setattr(SettingsService, "retrieve_setting", _recording_retrieve(calls))

    SettingsService._lookup_setting(GitlabConfig, CredentialTypes.GIT, "u1", "p", None, None, None)
    SettingsService._lookup_setting(GitlabConfig, CredentialTypes.GIT, "u1", "p", None, None, None, tool_name="gitlab")

    assert calls == [{"tool_name": None}, {"tool_name": None}, {"tool_name": "gitlab"}, {"tool_name": "gitlab"}]


def test_retrieve_setting_hands_tool_name_to_the_handler_chain():
    chain = MagicMock()
    chain.handle.return_value = None

    with patch("codemie.service.settings.settings.build_settings_handlers", return_value=chain):
        SettingsService.retrieve_setting({"k": "v"}, "a1", "s1", tool_name="github")
        SettingsService.retrieve_setting({"k": "v"}, "a1", "s1")

    with_name, without_name = chain.handle.call_args_list
    assert with_name.kwargs == {
        "search_fields": {"k": "v"},
        "assistant_id": "a1",
        "setting_id": "s1",
        "tool_name": "github",
    }
    assert without_name.kwargs == {
        "search_fields": {"k": "v"},
        "assistant_id": "a1",
        "setting_id": "s1",
        "tool_name": None,
    }


class _Recorder(SettingsHandler):
    """Terminal handler: records what reaches the end of the chain."""

    def __init__(self):
        self.kwargs = None

    def handle(self, search_fields, **kwargs):
        self.kwargs = kwargs
        return None


def _chain_ending_in_recorder():
    start = build_settings_handlers()
    last = start
    while last._next_handler:
        last = last._next_handler
    recorder = _Recorder()
    last.set_next(recorder)
    return start, recorder


def test_every_handler_forwards_tool_name_down_the_chain():
    start, recorder = _chain_ending_in_recorder()
    assistant = Mock(is_global=False, project="p")

    with (
        patch.object(settings_handler, "search_assistant", return_value=assistant),
        patch.object(settings_handler, "search_assistant_settings", return_value=None),
        patch.object(settings_handler.Settings, "get_by_fields", return_value=None),
    ):
        start.handle(
            {SearchFields.USER_ID: "u1", SearchFields.CREDENTIAL_TYPE: CredentialTypes.GIT},
            assistant_id="a1",
            setting_id="s1",
            tool_name="gitlab",
        )

    assert recorder.kwargs["tool_name"] == "gitlab"


def test_global_user_handler_early_exit_keeps_tool_name():
    """Without a user_id the global-user handler used to call the next handler with no kwargs at all."""
    start, recorder = _chain_ending_in_recorder()

    with patch.object(settings_handler.Settings, "get_by_fields", return_value=None):
        start.handle({SearchFields.CREDENTIAL_TYPE: CredentialTypes.GIT}, tool_name="gitlab")

    assert recorder.kwargs["tool_name"] == "gitlab"


def test_handler_chain_without_tool_name_carries_no_tool_name():
    start, recorder = _chain_ending_in_recorder()

    with patch.object(settings_handler.Settings, "get_by_fields", return_value=None):
        start.handle({SearchFields.USER_ID: "u1", SearchFields.CREDENTIAL_TYPE: CredentialTypes.GIT})

    assert "tool_name" not in recorder.kwargs


@patch("codemie.service.settings.settings.SettingsService")
@patch("codemie.service.tools.tool_metadata_service.toolkit_provider")
def test_initialize_tool_passes_the_tool_definition_name_to_get_config(mock_toolkit_provider, mock_settings_service):
    tool_class = Mock()
    tool_class.return_value = Mock()
    tool_definition = Mock()
    tool_definition.name = "gitlab"
    tool_definition.tool_class = tool_class
    tool_definition.settings_config = True
    toolkit = Mock()
    toolkit.get_definition.return_value = Mock(settings_config=True)
    mock_toolkit_provider.get_tool.return_value = tool_definition
    mock_toolkit_provider.get_toolkit.return_value = toolkit
    mock_settings_service.get_config.return_value = Mock()

    ToolkitService._initialize_tool(
        assistant_toolkit="vcs",
        assistant_tool=Tool(name="gitlab", description="d", label="GitLab"),
        user_id="u1",
        project_name="p",
        assistant_id="a1",
        tools_config=None,
    )

    assert mock_settings_service.get_config.call_args.kwargs["tool_name"] == "gitlab"


# ---------------------------------------------------------------------------------------------------------------
# Real get_config + real handler chain + real _initialize_tool, over an in-memory settings store.
# ---------------------------------------------------------------------------------------------------------------

USER_ID = "user-1"
PROJECT = "proj"
ASSISTANT_ID = "asst-1"

GITHUB_ID, GITLAB_ID, TOOLKIT_ID = "s-github", "s-gitlab", "s-toolkit-level"
JIRA_A_ID, JIRA_B_ID = "s-jira-a", "s-jira-b"
GITHUB_URL, GITLAB_URL, TOOLKIT_URL = "https://github.com", "https://git.epam.com", "https://git.example.org"

ORDERS = {"github_first": ["github", "gitlab"], "gitlab_first": ["gitlab", "github"]}
GIT_IDS = {"github": GITHUB_ID, "gitlab": GITLAB_ID}


def _row(setting_id: str, credential_type: CredentialTypes, values: dict[str, str]) -> Settings:
    return Settings(
        id=setting_id,
        user_id=USER_ID,
        project_name=PROJECT,
        credential_type=credential_type,
        setting_type=SettingType.USER,
        is_global=False,
        default=False,
        credential_values=[CredentialValues(key=k, value=v) for k, v in values.items()],
    )


def _git_row(setting_id: str, url: str, token: str) -> Settings:
    return _row(setting_id, CredentialTypes.GIT, {"url": url, "auth_type": "pat", "token": token})


def _jira_row(setting_id: str, token: str) -> Settings:
    return _row(setting_id, CredentialTypes.JIRA, {"url": "https://jira.example.org", "username": "u", "token": token})


def _row_matches(row: Settings, key, value) -> bool:
    key = str(getattr(key, "value", key)).replace(".keyword", "")
    if key == "credential_values.key":
        return any(cv.key == value for cv in row.credential_values)
    if key == "credential_values.value":
        return any(cv.value == value for cv in row.credential_values)
    return getattr(row, key) == value


class _Store:
    """In-memory stand-in for ``Settings.get_by_fields``: first row, in stored order, matching every field."""

    def __init__(self, rows: list[Settings]):
        self.rows = rows

    def get_by_fields(self, fields: dict):
        return next((r for r in self.rows if all(_row_matches(r, k, v) for k, v in fields.items())), None)

    def get_by_id(self, setting_id: str):
        return next((r for r in self.rows if r.id == setting_id), None)


def _git_rows() -> list[Settings]:
    """GitHub row first, GitLab row second (stored order matters for the first-row fallbacks)."""
    return [_git_row(GITHUB_ID, GITHUB_URL, "tk-gh"), _git_row(GITLAB_ID, GITLAB_URL, "tk-gl")]


def _tool(name: str, settings: Settings | None = None) -> ToolDetails:
    return ToolDetails(name=name, description=name, label=name, settings=settings)


def _tools(order: list[str], pins: dict[str, Settings]) -> list[ToolDetails]:
    """Assistant tools in the given inclusion order, each pinned to its entry in ``pins`` (absent: no pin)."""
    return [_tool(name, pins.get(name)) for name in order]


def _assistant(tools: list[ToolDetails], toolkit_settings: Settings | None = None, toolkit: str = "VCS"):
    return SimpleNamespace(
        id=ASSISTANT_ID,
        project=PROJECT,
        is_global=False,
        toolkits=[ToolKitDetails(toolkit=toolkit, tools=tools, settings=toolkit_settings)],
    )


def _mapping(*entries: tuple[str, str]):
    """A stored user mapping: (tool name, integration id) pairs in the given order."""
    return SimpleNamespace(tools_config=[ToolConfig(name=name, integration_id=sid) for name, sid in entries])


@contextmanager
def _world(rows: list[Settings], assistant, mapping=None):
    """Replace only the database boundary; the settings service, handler chain and toolkit service run for real."""
    store = _Store(rows)
    user = SimpleNamespace(id=USER_ID, has_access_to_application=lambda _project: True)
    with ExitStack() as stack:
        stack.enter_context(patch.object(Settings, "get_by_fields", side_effect=store.get_by_fields))
        # The id lookup is imported by name into both modules (pinned entries, explicit setting ids).
        for module in ("settings_util", "settings_handler"):
            stack.enter_context(
                patch(f"codemie.service.settings.{module}.search_settings_by_id", side_effect=store.get_by_id)
            )
        stack.enter_context(patch.object(settings_handler, "search_assistant", return_value=assistant))
        stack.enter_context(
            patch.object(settings_handler.assistant_user_mapping_service, "get_mapping", return_value=mapping)
        )
        stack.enter_context(patch.object(settings_handler, "get_current_user", return_value=user))
        stack.enter_context(patch.object(SettingsService, "_decrypt_credentials"))
        yield store


def _github_config(tool_name: str | None = "github", **kwargs):
    return SettingsService.get_config(
        GithubConfig, user_id=USER_ID, project_name=PROJECT, assistant_id=ASSISTANT_ID, tool_name=tool_name, **kwargs
    )


def _gitlab_config(tool_name: str | None = "gitlab", **kwargs):
    return SettingsService.get_config(
        GitlabConfig, user_id=USER_ID, project_name=PROJECT, assistant_id=ASSISTANT_ID, tool_name=tool_name, **kwargs
    )


def _assert_each_tool_gets_its_own_git_integration():
    github, gitlab = _github_config(), _gitlab_config()
    assert (github.url, github.token) == (GITHUB_URL, "tk-gh")
    assert (gitlab.url, gitlab.token) == (GITLAB_URL, "tk-gl")


class TestGetConfigResolvesGitToolsByName:
    """Criteria 1, 2, 7, 8: through the real ``get_config`` and handler chain, each Git tool gets its own row."""

    @pytest.mark.parametrize("order", ORDERS)
    @pytest.mark.parametrize("rows_reversed", [False, True], ids=["github_row_first", "gitlab_row_first"])
    def test_each_tool_resolves_its_own_pinned_integration(self, order, rows_reversed):
        rows = _git_rows()[::-1] if rows_reversed else _git_rows()
        by_id = {r.id: r for r in rows}
        tools = _tools(ORDERS[order], {"github": by_id[GITHUB_ID], "gitlab": by_id[GITLAB_ID]})

        with _world(rows, _assistant(tools)):
            _assert_each_tool_gets_its_own_git_integration()

    @pytest.mark.parametrize("order", ORDERS)
    def test_each_tool_resolves_its_own_mapped_integration(self, order):
        mapping = _mapping(*[(name, GIT_IDS[name]) for name in ORDERS[order]])

        with _world(_git_rows(), _assistant(_tools(ORDERS[order], {})), mapping):
            _assert_each_tool_gets_its_own_git_integration()

    @pytest.mark.parametrize("order", ORDERS)
    @pytest.mark.parametrize("mapped_tool", ["github", "gitlab"])
    def test_one_tool_mapped_and_the_other_pinned(self, order, mapped_tool):
        rows = _git_rows()
        pinned_tool = "gitlab" if mapped_tool == "github" else "github"
        pins = {pinned_tool: next(r for r in rows if r.id == GIT_IDS[pinned_tool])}

        with _world(rows, _assistant(_tools(ORDERS[order], pins)), _mapping((mapped_tool, GIT_IDS[mapped_tool]))):
            _assert_each_tool_gets_its_own_git_integration()

    def test_gitlab_config_with_github_pinned_first_and_no_oauth_row_gets_the_gitlab_row(self):
        """Acceptance criterion 8: before the change the first Git entry (GitHub) answered for GitLab too."""
        rows = _git_rows()
        tools = [_tool("github", rows[0]), _tool("gitlab", rows[1])]

        with _world(rows, _assistant(tools)):
            config = _gitlab_config()

        assert isinstance(config, GitlabConfig)
        assert (config.url, config.token) == (GITLAB_URL, "tk-gl")

    @pytest.mark.parametrize("order", ORDERS)
    def test_a_tool_without_an_entry_never_receives_its_siblings_pin(self, order):
        """Criterion 7, only one tool has an entry. The stored first Git row is the GitLab one, so a lend of the
        GitHub pin would show; what the user's own first row gives afterwards is the accepted non-goal."""
        rows = _git_rows()[::-1]
        github_row = next(r for r in rows if r.id == GITHUB_ID)

        with _world(rows, _assistant(_tools(ORDERS[order], {"github": github_row}))):
            config = _gitlab_config()

        assert (config.url, config.token) == (GITLAB_URL, "tk-gl")

    def test_a_mapping_for_the_sibling_does_not_override_an_explicit_integration_id(self):
        """Criterion 7, last sentence: only github is mapped, gitlab carries an explicit integration id."""
        explicit = ToolConfig(name="gitlab", integration_id=GITLAB_ID)
        assistant = _assistant(_tools(ORDERS["github_first"], {}))

        with _world(_git_rows(), assistant, _mapping(("github", GITHUB_ID))):
            config = _gitlab_config(tool_config=explicit)

        assert (config.url, config.token) == (GITLAB_URL, "tk-gl")

    @pytest.mark.parametrize("order", ORDERS)
    def test_per_tool_entries_win_over_a_toolkit_level_integration(self, order):
        """Criterion 2: a toolkit-level Git setting plus per-tool entries saved under the tools' names."""
        rows = [*_git_rows(), _git_row(TOOLKIT_ID, TOOLKIT_URL, "tk-toolkit")]
        by_id = {r.id: r for r in rows}
        tools = _tools(ORDERS[order], {"github": by_id[GITHUB_ID], "gitlab": by_id[GITLAB_ID]})

        with _world(rows, _assistant(tools, toolkit_settings=by_id[TOOLKIT_ID])):
            _assert_each_tool_gets_its_own_git_integration()

    def test_toolkit_level_integration_still_answers_for_a_tool_without_its_own_entry(self):
        """Toolkit-level settings are not another tool's entry: they keep falling back as today."""
        rows = [*_git_rows(), _git_row(TOOLKIT_ID, TOOLKIT_URL, "tk-toolkit")]
        by_id = {r.id: r for r in rows}
        tools = [_tool("github", by_id[GITHUB_ID]), _tool("gitlab")]

        with _world(rows, _assistant(tools, toolkit_settings=by_id[TOOLKIT_ID])):
            github, gitlab = _github_config(), _gitlab_config()

        assert github.token == "tk-gh"
        assert gitlab.token == "tk-toolkit"

    def test_mapping_slot_with_a_free_text_name_still_falls_back(self):
        """The mapping API's own example slot is named "Git" (routers/assistant_mapping.py); it matches no known
        tool, so it keeps answering for the github tool exactly as before."""
        assistant = _assistant(_tools(ORDERS["github_first"], {}))

        with _world(_git_rows(), assistant, _mapping(("Git", GITHUB_ID))):
            config = _github_config()

        assert isinstance(config, GithubConfig)
        assert (config.url, config.token) == (GITHUB_URL, "tk-gh")

    def test_without_a_tool_name_the_first_assistant_entry_answers_as_before(self):
        rows = _git_rows()
        tools = [_tool("github", rows[0]), _tool("gitlab", rows[1])]

        with _world(rows, _assistant(tools)):
            config = _gitlab_config(tool_name=None)

        assert (config.url, config.token) == (GITHUB_URL, "tk-gh")


class TestCredentialValidatorResolvesByToolName:
    """``ToolMetadataService.resolve_config`` (the save-time credential check) must answer like the runtime does."""

    @staticmethod
    def _resolve(tool_name: str, config_class):
        with (
            patch.object(ToolMetadataService, "requires_credentials", return_value=True),
            patch.object(ToolMetadataService, "get_config_class", return_value=config_class),
        ):
            return ToolMetadataService.resolve_config(
                tool_name=tool_name,
                toolkit_name="VCS",
                user_id=USER_ID,
                project_name=PROJECT,
                assistant_id=ASSISTANT_ID,
            )

    @pytest.mark.parametrize("tool_name, config_class", [("github", GithubConfig), ("gitlab", GitlabConfig)])
    def test_every_lookup_of_the_real_get_config_carries_the_tool_name(self, monkeypatch, tool_name, config_class):
        calls = []
        monkeypatch.setattr(SettingsService, "retrieve_setting", _recording_retrieve(calls))

        self._resolve(tool_name, config_class)

        assert calls
        assert all(call.get("tool_name") == tool_name for call in calls)

    def test_github_tool_does_not_validate_against_the_only_pinned_gitlab_entry(self):
        """Only gitlab is pinned: the assistant-scoped lookup the validator reaches must not lend it to github."""
        gitlab_row = _git_row(GITLAB_ID, GITLAB_URL, "tk-gl")
        assistant = _assistant([_tool("gitlab", gitlab_row), _tool("github")])

        with _world([gitlab_row], assistant):
            handler = AssistantSettingsHandler()
            fields = {SearchFields.USER_ID: USER_ID, SearchFields.CREDENTIAL_TYPE: CredentialTypes.GIT}
            github_hit = handler.handle(fields, assistant_id=ASSISTANT_ID, tool_name="github")
            gitlab_hit = handler.handle(fields, assistant_id=ASSISTANT_ID, tool_name="gitlab")

        assert gitlab_hit is not None and gitlab_hit.id == GITLAB_ID
        assert github_hit is None


class TestRepoLinkLookupIgnoresMappingsForOtherHosts:
    """The repo-URL gate on the mapping handler: a mapped integration answers a datasource repo only on its host."""

    GITHUB_REPO = "https://github.com/acme/docs"
    GITLAB_REPO = "https://git.example.com/acme/app"

    @staticmethod
    def _git_creds(repo_link: str):
        return SettingsService.get_git_creds(
            user_id=USER_ID, project_name=PROJECT, repo_link=repo_link, assistant_id=ASSISTANT_ID
        )

    def test_mapping_for_github_does_not_answer_the_gitlab_repo(self):
        rows = [_git_row(GITHUB_ID, GITHUB_URL, "tk-gh"), _git_row(GITLAB_ID, "https://git.example.com", "tk-gl")]

        with _world(rows, _assistant(_tools([], {})), _mapping(("github", GITHUB_ID))):
            github, gitlab = self._git_creds(self.GITHUB_REPO), self._git_creds(self.GITLAB_REPO)

        assert (github.url, github.token) == (GITHUB_URL, "tk-gh")
        assert (gitlab.url, gitlab.token) == ("https://git.example.com", "tk-gl")

    def test_mapping_for_github_without_a_gitlab_integration_returns_no_credentials_for_the_gitlab_repo(self):
        rows = [_git_row(GITHUB_ID, GITHUB_URL, "tk-gh")]

        with _world(rows, _assistant(_tools([], {})), _mapping(("github", GITHUB_ID))):
            gitlab = self._git_creds(self.GITLAB_REPO)

        assert (gitlab.url, gitlab.token) == ("", "")

    def test_mapping_slot_for_the_repos_own_host_is_used_even_when_another_slot_comes_first(self):
        rows = [_git_row(GITHUB_ID, GITHUB_URL, "tk-gh"), _git_row(GITLAB_ID, "https://git.example.com", "tk-gl")]
        mapping = _mapping(("github", GITHUB_ID), ("gitlab", GITLAB_ID))

        with _world(rows, _assistant(_tools([], {})), mapping):
            gitlab = self._git_creds(self.GITLAB_REPO)

        assert (gitlab.url, gitlab.token) == ("https://git.example.com", "tk-gl")


class TestGetConfigResolvesOtherCredentialTypesByName:
    """Criterion 5: another credential type with two tools resolves by name, and as before without one."""

    @staticmethod
    def _jira_token(tool_name: str | None) -> str:
        config = SettingsService.get_config(
            JiraConfig, user_id=USER_ID, project_name=PROJECT, assistant_id=ASSISTANT_ID, tool_name=tool_name
        )
        return config.token

    @pytest.mark.parametrize(
        ("tool_name", "expected_token"),
        [
            ("jira_reader", "tk-jira-a"),
            ("jira_writer", "tk-jira-b"),
            ("no_entry_saved_under_this_name", "tk-jira-a"),
            (None, "tk-jira-a"),
        ],
    )
    def test_jira_pinned_resolves_by_name_and_falls_back_to_first_match(self, tool_name, expected_token):
        rows = [_jira_row(JIRA_A_ID, "tk-jira-a"), _jira_row(JIRA_B_ID, "tk-jira-b")]
        tools = [_tool("jira_reader", rows[0]), _tool("jira_writer", rows[1])]

        with _world(rows, _assistant(tools, toolkit="Project Management")):
            assert self._jira_token(tool_name) == expected_token

    def test_jira_mapping_resolves_by_name_and_falls_back_to_first_usable_entry(self):
        rows = [_jira_row(JIRA_A_ID, "tk-jira-a"), _jira_row(JIRA_B_ID, "tk-jira-b")]
        mapping = _mapping(("jira_reader", JIRA_A_ID), ("jira_writer", JIRA_B_ID))
        assistant = _assistant([_tool("jira_reader"), _tool("jira_writer")], toolkit="Project Management")

        with _world(rows, assistant, mapping):
            by_name = {name: self._jira_token(name) for name in ("jira_reader", "jira_writer")}
            unnamed, unknown = self._jira_token(None), self._jira_token("other")

        assert by_name == {"jira_reader": "tk-jira-a", "jira_writer": "tk-jira-b"}
        assert (unnamed, unknown) == ("tk-jira-a", "tk-jira-a")


class TestInitializeToolBuildsEachVcsToolWithItsOwnIntegration:
    """``_initialize_tool`` with the real definitions, config classes, tool classes, settings service and handlers."""

    @staticmethod
    def _build(tool: ToolDetails, tools_config=None):
        return ToolkitService._initialize_tool(
            assistant_toolkit="VCS",
            assistant_tool=tool,
            user_id=USER_ID,
            project_name=PROJECT,
            assistant_id=ASSISTANT_ID,
            tools_config=tools_config,
        )

    def _assert_distinct_configs(self, tools: list[ToolDetails], tools_config=None):
        built = {tool.name: self._build(tool, tools_config) for tool in tools}
        github_config, gitlab_config = built["github"].config, built["gitlab"].config

        assert isinstance(github_config, GithubConfig)
        assert isinstance(gitlab_config, GitlabConfig)
        assert (github_config.url, github_config.token) == (GITHUB_URL, "tk-gh")
        assert (gitlab_config.url, gitlab_config.token) == (GITLAB_URL, "tk-gl")

    @pytest.mark.parametrize("order", ORDERS)
    def test_pinned_integrations(self, order):
        rows = _git_rows()
        tools = _tools(ORDERS[order], {"github": rows[0], "gitlab": rows[1]})

        with _world(rows, _assistant(tools)):
            self._assert_distinct_configs(tools)

    @pytest.mark.parametrize("order", ORDERS)
    def test_mapped_integrations(self, order):
        mapping = _mapping(*[(name, GIT_IDS[name]) for name in ORDERS[order]])
        tools = _tools(ORDERS[order], {})

        with _world(_git_rows(), _assistant(tools), mapping):
            self._assert_distinct_configs(tools)

    @pytest.mark.parametrize("order", ORDERS)
    def test_request_level_integration_ids(self, order):
        """The per-request tools_config (explicit integration ids) is matched to its tool by name."""
        tools_config = [ToolConfig(name=name, integration_id=GIT_IDS[name]) for name in ORDERS[order]]
        tools = _tools(ORDERS[order], {})

        with _world(_git_rows()[::-1], _assistant(tools)):
            self._assert_distinct_configs(tools, tools_config)

    @pytest.mark.parametrize("order", ORDERS)
    def test_toolkit_level_integration_plus_per_tool_entries(self, order):
        rows = [*_git_rows(), _git_row(TOOLKIT_ID, TOOLKIT_URL, "tk-toolkit")]
        by_id = {r.id: r for r in rows}
        tools = _tools(ORDERS[order], {"github": by_id[GITHUB_ID], "gitlab": by_id[GITLAB_ID]})

        with _world(rows, _assistant(tools, toolkit_settings=by_id[TOOLKIT_ID])):
            self._assert_distinct_configs(tools)


class TestPinnedPersonalIntegrationIsNotLentToOtherUsers:
    """EPMCDME-9907 review: an author's personal (USER-scoped) pin on a non-global assistant must resolve only
    for its owner. Anyone else falls through to their own settings, as before the pinned id was passed down."""

    AUTHOR_ID = "author-1"

    def _authors_row(self) -> Settings:
        row = _git_row(GITHUB_ID, GITHUB_URL, "tk-author-personal")
        row.user_id = self.AUTHOR_ID
        return row

    def test_another_user_does_not_receive_the_authors_personal_pin(self):
        author_row = self._authors_row()
        tool = _tool("github", author_row)

        with _world([author_row], _assistant([tool])):
            built = TestInitializeToolBuildsEachVcsToolWithItsOwnIntegration._build(tool)

        assert built is None

    def test_another_user_gets_their_own_integration_instead_of_the_authors(self):
        author_row = self._authors_row()
        own_row = _git_row("s-own", GITHUB_URL, "tk-own")
        tool = _tool("github", author_row)

        with _world([author_row, own_row], _assistant([tool])):
            built = TestInitializeToolBuildsEachVcsToolWithItsOwnIntegration._build(tool)

        assert built is not None
        assert built.config.token == "tk-own"
