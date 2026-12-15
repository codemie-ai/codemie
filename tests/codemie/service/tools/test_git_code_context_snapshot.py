# Copyright 2026 EPAM Systems, Inc. ("EPAM")
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     http://www.apache.org/licenses/LICENSE-2.0

"""Characterization (snapshot) test for main's CODE-context Git tools.

This guards AC1 of EPMCDME-14345: with one or more CODE contexts configured on the Git
toolkit, the tool names, args schemas and descriptions returned by
``ToolkitSettingService.get_git_tools_with_creds`` must stay byte-identical to main for
GitHub, GitLab and Bitbucket datasources. Later per-call-tools tasks in this plan must not
change this code path.
"""

import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Dict, List
from unittest.mock import MagicMock, patch

from langchain_core.language_models.fake_chat_models import FakeMessagesListChatModel

from codemie_tools.git.bitbucket.custom_bitbucket_wrapper import CustomBitbucketApiWrapper
from codemie_tools.git.github.custom_github_api_wrapper import CustomGitHubAPIWrapper
from codemie_tools.git.gitlab.custom_gitlab_api_wrapper import CustomGitLabAPIWrapper

from codemie.core.models import CodeFields, CodeRepoType
from codemie.service.tools.toolkit_settings_service import ToolkitSettingService

FIXTURE_PATH = Path(__file__).parent / "fixtures" / "git_code_context_tools_snapshot.json"

# One entry per CODE-context provider this snapshot covers. `init_target` is the dotted
# path of the provider's `init_*_api_wrapper` function as imported into its toolkit module
# (patching it there avoids any real network call / credential validation while leaving
# the real curated-tool construction path, `GitToolkit.get_toolkit` -> provider toolkit ->
# `CodeToolkit._tool_name` / `_tool_description`, untouched).
PROVIDERS: List[Dict[str, Any]] = [
    {
        "provider": "github",
        "repo_type": CodeRepoType.GITHUB,
        "repo_link": "https://github.com/example-org/example-repo.git",
        "init_target": "codemie_tools.git.github.github_toolkit.init_github_api_wrapper",
        "wrapper_cls": CustomGitHubAPIWrapper,
    },
    {
        "provider": "gitlab",
        "repo_type": CodeRepoType.GITLAB,
        "repo_link": "https://gitlab.com/example-org/example-repo.git",
        "init_target": "codemie_tools.git.gitlab.gitlab_toolkit.init_gitlab_api_wrapper",
        "wrapper_cls": CustomGitLabAPIWrapper,
    },
    {
        "provider": "bitbucket",
        "repo_type": CodeRepoType.BITBUCKET,
        "repo_link": "https://bitbucket.org/example-project/example-repo.git",
        "init_target": "codemie_tools.git.bitbucket.bitbucket_toolkit.init_bitbucket_api_wrapper",
        "wrapper_cls": CustomBitbucketApiWrapper,
    },
]


def _build_provider_tools(provider_cfg: Dict[str, Any]) -> List[Dict[str, Any]]:
    """Build the CODE-context Git tools for one provider via the real production path.

    Only the settings/credentials lookup and the provider's API-wrapper construction are
    patched (as instructed by the task), exactly as `ToolkitSettingService.get_git_tools_with_creds`
    is invoked in production: `SettingsService.get_git_creds` and the provider `init_*_api_wrapper`
    function. Everything else -- `GitToolkit.get_toolkit`, the provider toolkit's `get_tools`,
    and `CodeToolkit._tool_name` / `_tool_description` -- runs unmodified.
    """
    mock_repo = MagicMock()
    mock_repo.link = provider_cfg["repo_link"]
    mock_repo.branch = "main"
    mock_repo.get_type.return_value = provider_cfg["repo_type"]

    # SimpleNamespace (not MagicMock) so unset fields resolve to None via getattr(..., None),
    # matching a real Credentials object rather than auto-vivifying MagicMock attributes.
    creds = SimpleNamespace(
        token="fixture-fake-token",  # noqa: S106 - fixture-only placeholder, not a real secret
        token_name="fixture-token-name",
        auth_type="pat",
        app_id=None,
        private_key=None,
        installation_id=None,
        url=None,
    )

    code_fields = CodeFields(
        app_name="fixture-app",
        repo_name=f"fixture-{provider_cfg['provider']}-repo",
        index_type="code",
    )

    with (
        patch(
            "codemie.service.tools.toolkit_settings_service.get_indexed_repo",
            return_value=mock_repo,
        ),
        patch(
            "codemie.service.settings.settings.SettingsService.get_git_creds",
            return_value=creds,
        ),
        patch(
            "codemie.service.tools.toolkit_settings_service.get_llm_by_credentials",
            return_value=FakeMessagesListChatModel(responses=[]),
        ),
        patch(
            provider_cfg["init_target"],
            return_value=MagicMock(spec=provider_cfg["wrapper_cls"]),
        ),
    ):
        tools = ToolkitSettingService.get_git_tools_with_creds(
            code_fields=code_fields,
            project_name="fixture-project",
            user_id="fixture-user",
            llm_model="fixture-llm-model",
            request_uuid="fixture-request-uuid",
        )

    return [
        {
            "name": tool.name,
            "description": tool.description,
            "args_schema": tool.args_schema.model_json_schema(),
        }
        for tool in tools
    ]


def _build_actual_snapshot() -> Dict[str, List[Dict[str, Any]]]:
    return {provider_cfg["provider"]: _build_provider_tools(provider_cfg) for provider_cfg in PROVIDERS}


def test_code_context_git_tools_match_main_snapshot():
    """AC1: CODE-context Git tool names/schemas/descriptions equal main's, for every provider."""
    actual = _build_actual_snapshot()

    with open(FIXTURE_PATH, encoding="utf-8") as fixture_file:
        expected = json.load(fixture_file)

    assert actual == expected
