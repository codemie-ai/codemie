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
from unittest.mock import patch, MagicMock, PropertyMock

import pytest

from codemie.rest_api.models.settings import SettingType
from codemie.service.settings.base_settings import SearchFields
from codemie.service.settings.settings_util import (
    classify_entry_name,
    search_assistant,
    search_assistant_settings,
    get_assistant_settings_id,
    is_git_tool_name,
    repo_lookup_host,
    setting_matches_repo_host,
    user_can_access_setting,
)
from codemie_tools.base.models import CredentialTypes


def _make_user(user_id="user-1", project_names=None, is_admin=False):
    user = MagicMock()
    user.id = user_id
    user.project_names = project_names if project_names is not None else []
    user.has_access_to_application.side_effect = lambda project: is_admin or project in user.project_names
    return user


def _make_setting(setting_type, user_id=None, project_name="proj-a"):
    setting = MagicMock()
    setting.setting_type = setting_type
    setting.user_id = user_id
    setting.project_name = project_name
    return setting


def test_user_can_access_setting_none_fails_closed():
    user = _make_user()
    assert user_can_access_setting(None, user, "proj-a") is False


def test_user_can_access_own_user_setting():
    user = _make_user(user_id="user-1")
    setting = _make_setting(SettingType.USER, user_id="user-1")
    assert user_can_access_setting(setting, user, "proj-a") is True


def test_user_cannot_access_other_users_user_setting():
    user = _make_user(user_id="user-1")
    setting = _make_setting(SettingType.USER, user_id="user-2")
    assert user_can_access_setting(setting, user, "proj-a") is False


def test_user_can_access_project_setting_of_assistant_project():
    user = _make_user(user_id="user-1", project_names=["proj-a"])
    setting = _make_setting(SettingType.PROJECT, project_name="proj-a")
    assert user_can_access_setting(setting, user, assistant_project="proj-a") is True


def test_user_cannot_access_project_setting_of_other_membership_project():
    # User is a member of proj-b too, but the assistant lives in proj-a: strict scoping rejects it.
    user = _make_user(user_id="user-1", project_names=["proj-a", "proj-b"])
    setting = _make_setting(SettingType.PROJECT, project_name="proj-b")
    assert user_can_access_setting(setting, user, assistant_project="proj-a") is False


def test_user_cannot_access_project_setting_of_non_member_project():
    user = _make_user(user_id="user-1", project_names=["proj-a"])
    setting = _make_setting(SettingType.PROJECT, project_name="proj-b")
    assert user_can_access_setting(setting, user, assistant_project="proj-b") is False


def test_user_cannot_access_assistant_project_setting_without_membership():
    # Setting matches the assistant project, but the user is not a member of it.
    user = _make_user(user_id="user-1", project_names=["proj-a"])
    setting = _make_setting(SettingType.PROJECT, project_name="proj-c")
    assert user_can_access_setting(setting, user, assistant_project="proj-c") is False


def test_marketplace_allows_project_setting_of_other_membership_project():
    # Marketplace assistants relax project scoping to allow a PROJECT setting outside the
    # assistant's own project, but only when the user has access to that setting's project.
    user = _make_user(user_id="user-1", project_names=["proj-a", "proj-b"])
    setting = _make_setting(SettingType.PROJECT, project_name="proj-b")
    assert user_can_access_setting(setting, user, assistant_project="proj-a", marketplace=True) is True


def test_marketplace_rejects_project_setting_of_non_member_project():
    # The cross-project relaxation never opens a project the user cannot otherwise access.
    user = _make_user(user_id="user-1", project_names=["proj-a"])
    setting = _make_setting(SettingType.PROJECT, project_name="proj-b")
    assert user_can_access_setting(setting, user, assistant_project="proj-a", marketplace=True) is False


def test_marketplace_rejects_project_setting_without_assistant_project_when_not_member():
    user = _make_user(user_id="user-1", project_names=[])
    setting = _make_setting(SettingType.PROJECT, project_name="proj-b")
    assert user_can_access_setting(setting, user, assistant_project=None, marketplace=True) is False


def test_marketplace_still_rejects_other_users_user_setting():
    # The USER owner-only invariant holds even for marketplace: another user's personal
    # integration is never accessible.
    user = _make_user(user_id="user-1")
    setting = _make_setting(SettingType.USER, user_id="user-2")
    assert user_can_access_setting(setting, user, assistant_project="proj-a", marketplace=True) is False


def test_marketplace_allows_own_user_setting():
    user = _make_user(user_id="user-1")
    setting = _make_setting(SettingType.USER, user_id="user-1", project_name="proj-b")
    assert user_can_access_setting(setting, user, assistant_project="proj-a", marketplace=True) is True


def test_marketplace_none_still_fails_closed():
    user = _make_user()
    assert user_can_access_setting(None, user, "proj-a", marketplace=True) is False


@patch("codemie.rest_api.models.assistant.Assistant.get_by_id")
def test_search_assistant_actuall(mock_get_assistant):
    search_assistant(assistant_id="12345")

    mock_get_assistant.assert_called_once_with("12345")


@patch("codemie.service.assistant.VirtualAssistantService.get")
def test_search_assistant_virtual(mock_get_v_assistant):
    search_assistant(assistant_id="Virtual_blahblah")

    mock_get_v_assistant.assert_called_once_with("Virtual_blahblah")


def test_get_assistant_settings_id():
    mock_tool = MagicMock()
    mock_tool.name = 'aws_create_ec2'
    mock_tool.settings = PropertyMock(id='tool_setting')

    mock_assistant = MagicMock(
        toolkits=[
            MagicMock(
                toolkit='aws',
                tools=[mock_tool],
                settings=PropertyMock(id='toolkit_setting', credential_type='aws'),
            )
        ]
    )

    result = get_assistant_settings_id(assistant=mock_assistant, credential_type='aws')

    assert result == 'toolkit_setting'

    result = get_assistant_settings_id(assistant=mock_assistant, credential_type=PropertyMock(value='aws_create_ec2'))

    assert result == 'tool_setting'

    result = get_assistant_settings_id(assistant=mock_assistant, credential_type=PropertyMock(value='other'))

    assert result is None


def _ref(setting_id, credential_type=CredentialTypes.GIT):
    return SimpleNamespace(id=setting_id, credential_type=credential_type)


def _tool(name, setting_id=None, credential_type=CredentialTypes.GIT):
    return SimpleNamespace(name=name, settings=_ref(setting_id, credential_type) if setting_id else None)


def _toolkit(tools, setting_id=None, credential_type=CredentialTypes.GIT):
    return SimpleNamespace(
        toolkit="vcs",
        tools=tools,
        settings=_ref(setting_id, credential_type) if setting_id else None,
    )


def _assistant(*toolkits):
    return SimpleNamespace(toolkits=list(toolkits))


@pytest.mark.parametrize(
    "tool_name, entry_name, expected",
    [
        ("github", "github", "own"),
        ("gitlab", "gitlab", "own"),
        ("github", "gitlab", "other_git_tool"),
        ("gitlab", "github", "other_git_tool"),
        ("github", "jira", "unrelated"),
        ("github", "Github", "own"),
        ("gitlab", "GitLab", "own"),
        ("github", "GitLab", "other_git_tool"),
        ("GITHUB", "gitlab", "other_git_tool"),
        ("custom_git", "github", "unrelated"),
        ("github", "custom_git", "unrelated"),
        (None, "github", "unrelated"),
        ("github", None, "unrelated"),
        (None, None, "unrelated"),
        ("", "", "unrelated"),
    ],
)
def test_classify_entry_name(tool_name, entry_name, expected):
    assert classify_entry_name(tool_name, entry_name) == expected


GIT_NAME_TO_ID = [("github", "gh-id"), ("gitlab", "gl-id")]


@pytest.mark.parametrize("gitlab_first", [False, True])
@pytest.mark.parametrize("tool_name, expected_id", GIT_NAME_TO_ID)
def test_get_assistant_settings_id_returns_own_git_entry_in_both_toolkit_orders(gitlab_first, tool_name, expected_id):
    github = _toolkit([_tool("github", "gh-id")])
    gitlab = _toolkit([_tool("gitlab", "gl-id")])
    assistant = _assistant(gitlab, github) if gitlab_first else _assistant(github, gitlab)

    assert get_assistant_settings_id(assistant, CredentialTypes.GIT, tool_name=tool_name) == expected_id


@pytest.mark.parametrize("gitlab_first", [False, True])
@pytest.mark.parametrize("tool_name, expected_id", GIT_NAME_TO_ID)
def test_get_assistant_settings_id_returns_own_git_entry_in_same_toolkit(gitlab_first, tool_name, expected_id):
    tools = [_tool("gitlab", "gl-id"), _tool("github", "gh-id")]
    if not gitlab_first:
        tools.reverse()
    assistant = _assistant(_toolkit(tools))

    assert get_assistant_settings_id(assistant, CredentialTypes.GIT, tool_name=tool_name) == expected_id


@pytest.mark.parametrize("tool_name, expected_id", GIT_NAME_TO_ID)
def test_get_assistant_settings_id_own_entry_wins_over_toolkit_level_setting(tool_name, expected_id):
    assistant = _assistant(
        _toolkit([_tool("github", "gh-id")], setting_id="toolkit-a"),
        _toolkit([_tool("gitlab", "gl-id")], setting_id="toolkit-b"),
    )

    assert get_assistant_settings_id(assistant, CredentialTypes.GIT, tool_name=tool_name) == expected_id


def test_get_assistant_settings_id_never_returns_other_git_tool_entry():
    # Only gitlab is saved; the github tool must not borrow it, neither by type nor by "git" substring.
    assistant = _assistant(_toolkit([_tool("gitlab", "gl-id")]))

    assert get_assistant_settings_id(assistant, CredentialTypes.GIT, tool_name="github") is None


def test_get_assistant_settings_id_never_returns_other_git_entry_matching_by_substring_only():
    # The sibling entry carries settings of another type, so only the "git" substring would match it.
    sibling = _tool("gitlab", "other-type-id", credential_type=CredentialTypes.JIRA)
    assistant = _assistant(_toolkit([sibling]))

    assert get_assistant_settings_id(assistant, CredentialTypes.GIT, tool_name="github") is None


def test_get_assistant_settings_id_matches_entry_names_case_insensitively():
    assistant = _assistant(_toolkit([_tool("GitHub", "gh-id"), _tool("GitLab", "gl-id")]))

    assert get_assistant_settings_id(assistant, CredentialTypes.GIT, tool_name="gitlab") == "gl-id"
    assert get_assistant_settings_id(assistant, CredentialTypes.GIT, tool_name="github") == "gh-id"


def test_get_assistant_settings_id_differently_cased_sibling_entry_is_never_lent():
    assistant = _assistant(_toolkit([_tool("GitLab", "gl-id")]))

    assert get_assistant_settings_id(assistant, CredentialTypes.GIT, tool_name="github") is None


def test_get_assistant_settings_id_deleted_own_row_does_not_fall_to_sibling():
    # The own entry keeps its stored id (the row may be gone); the helper stops there and
    # the caller's lookup of that id yields nothing instead of the sibling's integration.
    assistant = _assistant(_toolkit([_tool("gitlab", "gl-id"), _tool("github", "deleted-id")]))

    assert get_assistant_settings_id(assistant, CredentialTypes.GIT, tool_name="github") == "deleted-id"


def test_get_assistant_settings_id_own_entry_without_settings_falls_back_to_toolkit_setting():
    assistant = _assistant(_toolkit([_tool("github"), _tool("gitlab", "gl-id")], setting_id="toolkit-id"))

    assert get_assistant_settings_id(assistant, CredentialTypes.GIT, tool_name="github") == "toolkit-id"


def test_get_assistant_settings_id_own_entry_without_settings_ignores_sibling_entry():
    assistant = _assistant(_toolkit([_tool("github"), _tool("gitlab", "gl-id")]))

    assert get_assistant_settings_id(assistant, CredentialTypes.GIT, tool_name="github") is None


def test_get_assistant_settings_id_unknown_name_keeps_first_match():
    assistant = _assistant(_toolkit([_tool("gitlab", "gl-id"), _tool("github", "gh-id")]))

    assert get_assistant_settings_id(assistant, CredentialTypes.GIT, tool_name="custom") == "gl-id"


def test_get_assistant_settings_id_unknown_name_still_matches_unrelated_entry():
    assistant = _assistant(_toolkit([_tool("custom_git", "custom-id")]))

    assert get_assistant_settings_id(assistant, CredentialTypes.GIT, tool_name="other") == "custom-id"


@pytest.mark.parametrize("tool_name", [None, ""])
def test_get_assistant_settings_id_without_tool_name_keeps_first_match(tool_name):
    assistant = _assistant(_toolkit([_tool("gitlab", "gl-id")]), _toolkit([_tool("github", "gh-id")]))

    assert get_assistant_settings_id(assistant, CredentialTypes.GIT, tool_name=tool_name) == "gl-id"
    assert get_assistant_settings_id(assistant, CredentialTypes.GIT) == "gl-id"


@pytest.mark.parametrize(
    "name, expected",
    [
        ("github", True),
        ("gitlab", True),
        ("Github", True),
        ("GitLab", True),
        ("jira", False),
        ("custom_git", False),
        ("", False),
        (None, False),
    ],
)
def test_is_git_tool_name(name, expected):
    assert is_git_tool_name(name) is expected


def _two_jira_tools_assistant():
    jira_a = _tool("jira_a", "ja-id", credential_type=CredentialTypes.JIRA)
    jira_b = _tool("jira_b", "jb-id", credential_type=CredentialTypes.JIRA)
    return _assistant(_toolkit([jira_a, jira_b]))


@pytest.mark.parametrize("tool_name, expected_id", [("jira_a", "ja-id"), ("jira_b", "jb-id")])
def test_get_assistant_settings_id_jira_with_two_tools_returns_entry_saved_under_tool_name(tool_name, expected_id):
    assistant = _two_jira_tools_assistant()

    assert get_assistant_settings_id(assistant, CredentialTypes.JIRA, tool_name=tool_name) == expected_id


def test_get_assistant_settings_id_jira_own_entry_wins_over_toolkit_level_setting():
    jira_b = _tool("jira_b", "jb-id", credential_type=CredentialTypes.JIRA)
    assistant = _assistant(_toolkit([jira_b], setting_id="toolkit-id", credential_type=CredentialTypes.JIRA))

    assert get_assistant_settings_id(assistant, CredentialTypes.JIRA, tool_name="jira_b") == "jb-id"


@pytest.mark.parametrize("tool_name", [None, "", "jira_unknown"])
def test_get_assistant_settings_id_jira_without_matching_name_keeps_first_match(tool_name):
    assistant = _two_jira_tools_assistant()

    assert get_assistant_settings_id(assistant, CredentialTypes.JIRA, tool_name=tool_name) == "ja-id"


def test_get_assistant_settings_id_warns_when_named_tool_has_no_own_entry():
    assistant = _assistant(_toolkit([_tool("gitlab", "gl-id")]))

    with patch("codemie.service.settings.settings_util.logger") as log:
        get_assistant_settings_id(assistant, CredentialTypes.GIT, tool_name="github")

    log.warning.assert_called_once()
    assert "github" in log.warning.call_args.args[0]


def test_get_assistant_settings_id_does_not_warn_when_own_entry_found():
    assistant = _assistant(_toolkit([_tool("github", "gh-id")]))

    with patch("codemie.service.settings.settings_util.logger") as log:
        get_assistant_settings_id(assistant, CredentialTypes.GIT, tool_name="github")

    log.warning.assert_not_called()


def test_get_assistant_settings_id_does_not_warn_without_candidates_or_tool_name():
    jira_only = _assistant(_toolkit([_tool("jira", "j-id", CredentialTypes.JIRA)]))
    git_only = _assistant(_toolkit([_tool("gitlab", "gl-id")]))

    with patch("codemie.service.settings.settings_util.logger") as log:
        get_assistant_settings_id(jira_only, CredentialTypes.GIT, tool_name="github")
        get_assistant_settings_id(git_only, CredentialTypes.GIT)

    log.warning.assert_not_called()


def test_get_assistant_settings_id_logs_info_when_substring_branch_answers():
    # Settings of another type: only the "git" substring of the name makes this entry match.
    assistant = _assistant(_toolkit([_tool("custom_git", "sub-id", credential_type=CredentialTypes.JIRA)]))

    with patch("codemie.service.settings.settings_util.logger") as log:
        result = get_assistant_settings_id(assistant, CredentialTypes.GIT)

    assert result == "sub-id"
    log.info.assert_called_once()


@patch("codemie.service.settings.settings_util.search_settings_by_id")
def test_search_assistant_settings_forwards_tool_name(mock_search_by_id):
    assistant = _assistant(_toolkit([_tool("gitlab", "gl-id")]), _toolkit([_tool("github", "gh-id")]))
    mock_search_by_id.return_value = "row"
    search_fields = {SearchFields.CREDENTIAL_TYPE: CredentialTypes.GIT}

    result = search_assistant_settings(assistant, search_fields, None, tool_name="github")

    assert result == "row"
    mock_search_by_id.assert_called_once_with(setting_id="gh-id")


@patch("codemie.service.settings.settings_util.search_settings_by_id")
def test_search_assistant_settings_without_tool_name_keeps_first_match(mock_search_by_id):
    assistant = _assistant(_toolkit([_tool("gitlab", "gl-id")]), _toolkit([_tool("github", "gh-id")]))
    search_fields = {SearchFields.CREDENTIAL_TYPE: CredentialTypes.GIT}

    search_assistant_settings(assistant, search_fields, None)

    mock_search_by_id.assert_called_once_with(setting_id="gl-id")


def _git_setting(url):
    return SimpleNamespace(credential=lambda key: url if key == "url" else None)


def _repo_fields(value, key="url"):
    return {SearchFields.CREDENTIAL_VALUES_KEY: key, SearchFields.CREDENTIAL_VALUES_VALUE: value}


@pytest.mark.parametrize(
    "fields, expected",
    [
        (_repo_fields("https://github.com/acme/docs"), "https://github.com"),
        (_repo_fields("https://GitLab.example.com:8443/a/b"), "https://gitlab.example.com:8443"),
        (_repo_fields("https://github.com"), "https://github.com"),
        (_repo_fields("not a url"), None),
        (_repo_fields(None), None),
        (_repo_fields("https://github.com/acme/docs", key="auth_type"), None),
        ({SearchFields.CREDENTIAL_TYPE: CredentialTypes.GIT}, None),
    ],
)
def test_repo_lookup_host(fields, expected):
    assert repo_lookup_host(fields) == expected


@pytest.mark.parametrize(
    "setting_url, expected",
    [
        ("https://github.com", True),
        ("https://github.com/", True),
        ("https://GitHub.com/acme", True),
        ("https://gitbud.epam.com", False),
        ("http://github.com", True),  # public GitHub: scheme ignored
        ("", False),
        (None, False),
    ],
)
def test_setting_matches_repo_host_compares_scheme_and_host(setting_url, expected):
    fields = _repo_fields("https://github.com/acme/docs")

    assert setting_matches_repo_host(_git_setting(setting_url), fields) is expected


@pytest.mark.parametrize(
    "setting_url, repo_link, expected",
    [
        ("https://api.github.com", "https://github.com/acme/docs", True),
        ("https://api.github.com/", "https://github.com", True),
        ("https://github.com", "https://api.github.com", True),
        ("http://api.github.com", "https://github.com/acme/docs", True),
        ("http://ghe.corp.com", "https://ghe.corp.com/acme/docs", False),
        ("https://api.github.com", "https://gitlab.example.com/acme/docs", False),
        ("https://api.github.com", "https://ghe.corp.com/acme/docs", False),
        ("https://ghe.corp.com/api/v3", "https://github.com/acme/docs", False),
        ("https://ghe.corp.com/api/v3", "https://ghe.corp.com/acme/docs", True),
        ("https://api.gitlab.example.com", "https://gitlab.example.com/acme/docs", False),
    ],
)
def test_setting_matches_repo_host_treats_public_github_hosts_as_one(setting_url, repo_link, expected):
    assert setting_matches_repo_host(_git_setting(setting_url), _repo_fields(repo_link)) is expected


def test_setting_matches_repo_host_fails_closed_on_a_missing_setting_for_a_repo_lookup():
    assert setting_matches_repo_host(None, _repo_fields("https://github.com/acme/docs")) is False


def test_setting_matches_repo_host_accepts_anything_when_the_lookup_is_not_by_url():
    fields = {SearchFields.CREDENTIAL_TYPE: CredentialTypes.GIT}

    assert setting_matches_repo_host(_git_setting("https://elsewhere.example.com"), fields) is True
    assert setting_matches_repo_host(None, fields) is True
