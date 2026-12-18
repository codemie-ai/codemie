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

from typing import Literal, Optional

from codemie.configs import logger
from codemie.core.utils import get_url_domain
from codemie.rest_api.models.assistant import Assistant
from codemie.rest_api.security.user import User
from codemie.service.assistant import VirtualAssistantService, VIRTUAL_ASSISTANT_PREFIX
from codemie.rest_api.models.settings import Settings, SettingsBase, SettingType
from codemie.service.settings.base_settings import SearchFields
from codemie_integrations.rules.github_urls import github_api_base_url
from codemie_tools.core.vcs.github.tools_vars import GITHUB_TOOL
from codemie_tools.core.vcs.gitlab.tools_vars import GITLAB_TOOL

_GITHUB_API_URL = "https://api.github.com"
_GIT_TOOL_NAMES = frozenset({GITHUB_TOOL.name.casefold(), GITLAB_TOOL.name.casefold()})


def user_can_access_setting(
    setting: Optional[SettingsBase],
    user: User,
    assistant_project: Optional[str],
    marketplace: bool = False,
) -> bool:
    """Return True if ``user`` may use ``setting`` as an integration for ``assistant_project``.

    Access rule (conditional on assistant type):
    - USER settings: only the owner of the setting. Applies to both assistant types, so
      another user's personal integration is never accessible.
    - PROJECT settings:
      - project-shared assistants (``marketplace=False``): strictly the assistant's own
        project — the setting's ``project_name`` must equal ``assistant_project`` AND the
        user must have access to that project (via ``User.has_access_to_application``).
        Integrations from any other project (even a project the user is also a member of)
        are rejected.
      - marketplace assistants (``marketplace=True``): the integration is not tied to the
        assistant's own project, so any project may match, but the user must still have
        access to *that* integration's own project (via ``User.has_access_to_application``).
        This still lets a marketplace assistant reference a different project than its own,
        it just never opens a project the requesting user cannot otherwise reach. The USER
        owner-only rule is unchanged, so this only ever concerns PROJECT credentials, never
        other users' personal ones.

    Used to gate per-user tool mappings both on save and defensively at runtime, so a stale
    or forged mapping can never surface credentials the current user has no access to. Fails
    closed on a missing setting.
    """
    if setting is None:
        return False

    if setting.setting_type == SettingType.PROJECT:
        if marketplace:
            return user.has_access_to_application(setting.project_name)
        return (
            bool(assistant_project)
            and setting.project_name == assistant_project
            and user.has_access_to_application(assistant_project)
        )

    return bool(setting.user_id) and setting.user_id == user.id


def search_settings_by_id(setting_id: str) -> Settings | None:
    try:
        settings = Settings.get_by_id(setting_id)
        return settings
    except Exception as e:
        logger.info(f"Failed to retrieve specified assistant settings: {e}, settings_id: {setting_id}")
        return None


def search_assistant(assistant_id) -> Assistant:
    is_virtual_assistant = assistant_id.startswith(VIRTUAL_ASSISTANT_PREFIX)

    if is_virtual_assistant:
        return VirtualAssistantService.get(assistant_id)
    else:
        return Assistant.get_by_id(assistant_id)


def is_git_tool_name(name: str | None) -> bool:
    """True when ``name`` is one of the known Git tool names (github, gitlab), ignoring case."""
    return bool(name) and name.casefold() in _GIT_TOOL_NAMES


def classify_entry_name(tool_name: str | None, entry_name: str | None) -> Literal["own", "other_git_tool", "unrelated"]:
    """Relate a saved toolkit entry name to the tool that asks for its integration.

    Names compare case-insensitively, so a client that stores "GitLab" for the gitlab tool is still its own
    entry. "own": the names are equal. "other_git_tool": both are known Git tool names and differ, so the
    entry belongs to a sibling Git tool and must never lend its integration. Anything else (a missing
    name, unknown names) is "unrelated" and keeps the pre-existing matching.
    """
    if not tool_name or not entry_name:
        return "unrelated"
    tool_key, entry_key = tool_name.casefold(), entry_name.casefold()
    if tool_key == entry_key:
        return "own"
    if tool_key in _GIT_TOOL_NAMES and entry_key in _GIT_TOOL_NAMES:
        return "other_git_tool"
    return "unrelated"


def _find_own_entry_settings_id(assistant, credential_type, tool_name: str):
    for toolkit in assistant.toolkits:
        for tool in toolkit.tools:
            if (
                tool.settings
                and tool.settings.credential_type == credential_type
                and classify_entry_name(tool_name, tool.name) == "own"
            ):
                logger.debug(f"Found assistant Tool settings for {credential_type} saved under tool {tool_name}")
                return tool.settings.id
    return None


def _match_tool_settings(tool, credential_type, tool_name: str | None):
    """The tool's settings when its name contains the credential type or its settings have that type, else None."""
    if credential_type.value.lower() in tool.name.lower() and tool.settings:
        logger.info(
            f"Resolved assistant Tool settings for {credential_type} by name substring: "
            f"entry={tool.name}, requested_tool={tool_name}"
        )
        return tool.settings
    if tool.settings and tool.settings.credential_type == credential_type:
        logger.debug(f"Found assistant Tool settings for {credential_type}")
        return tool.settings
    return None


def _scan_assistant_settings_id(assistant, credential_type, tool_name: str | None):
    """First-match scan. Returns (settings_id, skipped_other_git_tool); entries of a sibling Git tool are skipped."""
    skipped_other_git_tool = False
    for toolkit in assistant.toolkits:
        if toolkit.settings and (toolkit.settings.credential_type == credential_type):
            logger.debug(f"Found assistant Toolkit settings for {credential_type}")
            return toolkit.settings.id, skipped_other_git_tool
        for tool in toolkit.tools:
            if classify_entry_name(tool_name, tool.name) == "other_git_tool":
                skipped_other_git_tool = skipped_other_git_tool or bool(tool.settings)
                continue
            matched = _match_tool_settings(tool, credential_type, tool_name)
            if matched is not None:
                return matched.id, skipped_other_git_tool
    return None, skipped_other_git_tool


def get_assistant_settings_id(assistant, credential_type, tool_name: str | None = None):
    if tool_name:
        own_settings_id = _find_own_entry_settings_id(assistant, credential_type, tool_name)
        if own_settings_id:
            return own_settings_id

    settings_id, skipped_other_git_tool = _scan_assistant_settings_id(assistant, credential_type, tool_name)
    if tool_name and (settings_id or skipped_other_git_tool):
        logger.warning(
            f"No assistant settings saved under tool name {tool_name} for {credential_type}; "
            f"fell back to {'a toolkit-level or differently named entry' if settings_id else 'no integration'}"
        )
    return settings_id


_URL_KEY = "url"


def _host_of(url) -> str | None:
    """``scheme://host[:port]`` of a URL, lower-cased; None when it is not a URL."""
    try:
        return get_url_domain(url).casefold()
    except ValueError:
        return None


def repo_lookup_host(search_fields: dict) -> str | None:
    """Host a repo-link lookup searches for, or None when the lookup is not a search by stored ``url``.

    ``SettingsService._find_setting`` sets the url key and the repo link (or its bare domain, on the second
    pass) only for datasource Git lookups, so every other lookup keeps today's behaviour.
    """
    if search_fields.get(SearchFields.CREDENTIAL_VALUES_KEY) != _URL_KEY:
        return None
    return _host_of(search_fields.get(SearchFields.CREDENTIAL_VALUES_VALUE))


def setting_matches_repo_host(setting: SettingsBase | None, search_fields: dict) -> bool:
    """False when a repo-link lookup asks for one host and ``setting`` is an integration for another.

    A pin or mapping chosen without looking at the repo must not answer for a repo on a different host:
    its token would be sent to the wrong server. Lookups that are not by url always match.
    """
    host = repo_lookup_host(search_fields)
    if host is None:
        return True
    return setting is not None and _same_origin(_host_of(setting.credential(_URL_KEY)), host)


def _same_origin(setting_host: str | None, repo_host: str) -> bool:
    """Equal origins, or both public GitHub (scheme ignored).

    An integration saved with the default ``https://api.github.com`` API URL serves repos on
    ``https://github.com`` (``github_api_base_url`` maps both hosts to the API URL).
    Every other host, including a GHE one, stays a strict match."""
    if setting_host is None:
        return False
    if setting_host == repo_host:
        return True
    return github_api_base_url(setting_host) == github_api_base_url(repo_host) == _GITHUB_API_URL


def search_assistant_settings_for_repo(assistant: Assistant, search_fields: dict):
    """The assistant's pinned integration (toolkit-level or per tool) whose url is on the repo's host, or None."""
    credential_type = search_fields.get(SearchFields.CREDENTIAL_TYPE)
    for toolkit in assistant.toolkits:
        for pinned in [toolkit.settings, *(tool.settings for tool in toolkit.tools)]:
            if not pinned or pinned.credential_type != credential_type:
                continue
            setting = search_settings_by_id(setting_id=pinned.id)
            if setting_matches_repo_host(setting, search_fields):
                return setting
    return None


def search_assistant_settings(assistant: Assistant, search_fields: dict, settings, tool_name: str | None = None):
    settings_id = get_assistant_settings_id(
        assistant, search_fields.get(SearchFields.CREDENTIAL_TYPE), tool_name=tool_name
    )
    if settings_id:
        settings = search_settings_by_id(setting_id=settings_id)

    return settings
