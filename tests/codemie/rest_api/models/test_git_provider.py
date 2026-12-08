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

from codemie.core.models import CodeRepoType
from codemie.rest_api.models.settings import CredentialValues, Credentials, Settings
from codemie.service.settings.git_provider import git_provider
from codemie.service.settings.settings import SettingsService
from codemie_tools.base.models import CredentialTypes

GITLAB_URL = "https://gitlab.com/group/repo"


def _setting(*pairs: tuple[str, str]) -> Settings:
    return Settings(
        project_name="p",
        credential_type=CredentialTypes.GIT,
        credential_values=[CredentialValues(key=k, value=v) for k, v in pairs],
    )


def test_stored_github_wins_over_gitlab_url():
    setting = _setting(("url", GITLAB_URL), ("provider", "github"))
    assert git_provider(setting) == CodeRepoType.GITHUB


def test_stored_gitlab_wins_over_github_url():
    setting = _setting(("url", "https://github.com/org/repo"), ("provider", "gitlab"))
    assert git_provider(setting) == CodeRepoType.GITLAB


def test_absent_provider_falls_back_to_url_rule():
    setting = _setting(("url", GITLAB_URL))
    assert git_provider(setting) == CodeRepoType.from_link(GITLAB_URL)


def test_unknown_stored_provider_is_unknown():
    setting = _setting(("url", GITLAB_URL), ("provider", "bitbucket"))
    assert git_provider(setting) == CodeRepoType.UNKNOWN


def test_credentials_model_accepts_provider():
    assert Credentials(url=GITLAB_URL, provider="github").provider.value == "github"
    assert Credentials(url=GITLAB_URL).provider is None


def test_git_provider_lives_outside_the_settings_model_module():
    """CR-003: the resolution accessor is its own module; the settings model keeps only GitProvider and the field."""
    import importlib.util

    import codemie.rest_api.models.settings as settings_models

    assert "git_provider" not in vars(settings_models)
    assert importlib.util.find_spec("codemie.service.settings.git_provider") is not None


def test_provider_is_not_a_sensitive_field():
    assert "provider" not in SettingsService.LIST_OF_SENSITIVE_FIELDS
