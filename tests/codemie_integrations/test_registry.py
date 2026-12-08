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

"""The registry builds an Api from a config by its class, after the URL and host rules."""

import pytest

from codemie_integrations.config import CodeMieToolConfig, GithubConfig, GitlabConfig, JiraConfig
from codemie_integrations.registry import ApiRegistry
from codemie_integrations.rules.github_urls import github_api_origin
from codemie_integrations.values import Refusal


class _FakeApi:
    def __init__(self, config, **options):
        self.config = config
        self.options = options


@pytest.fixture
def registry():
    registry = ApiRegistry()
    registry.register(GitlabConfig, _FakeApi)
    registry.register(GithubConfig, _FakeApi)
    return registry


def test_registry_builds_the_registered_api(registry):
    config = GitlabConfig(url="https://gitlab.example.com", token="t")

    api = registry.api_for(config)

    assert isinstance(api, _FakeApi)
    assert api.config is config


def test_registry_passes_options_to_the_factory(registry):
    api = registry.api_for(GitlabConfig(url="https://gitlab.example.com", token="t"), token_name="deploy")

    assert api.options == {"token_name": "deploy"}


def test_unregistered_config_class_is_refused(registry):
    result = registry.api_for(JiraConfig(url="https://jira.example.com", token="t"))

    assert result == Refusal("config type is not a supported integration")


def test_register_twice_with_another_factory_raises(registry):
    with pytest.raises(ValueError):
        registry.register(GitlabConfig, lambda config: config)


@pytest.mark.parametrize(
    ("url", "reason"),
    [
        ("ftp://gitlab.example.com", "url scheme must be http or https"),
        ("https://user:pw@gitlab.example.com", "url must not carry userinfo"),
        ("https://gitlab.example.com/#x", "url must not carry a fragment"),
        ("https://gitlab.example.com/a#", "url must not carry a fragment"),
        ("https:///path", "url has no host"),
        ("   ", "missing or empty url"),
    ],
)
def test_bad_urls_are_refused(registry, url, reason):
    assert registry.api_for(GitlabConfig(url=url, token="t")) == Refusal(reason)


def test_github_enterprise_cloud_host_is_served(registry):
    config = GithubConfig(url="https://octo.ghe.com", token="t")

    assert isinstance(registry.api_for(config), _FakeApi)


def test_github_missing_url_is_refused(registry):
    assert registry.api_for(GithubConfig(url=None, token="t")) == Refusal("missing or empty url")


def test_ghe_suffix_applies_to_github_only(registry):
    assert isinstance(registry.api_for(GitlabConfig(url="https://gitlab.ghe.com", token="t")), _FakeApi)


class _OtherConfig(CodeMieToolConfig):
    url: str = "https://other.example.com"


def test_module_level_api_for_uses_the_default_registry():
    from codemie_integrations import registry as module

    assert isinstance(module.REGISTRY, ApiRegistry)
    assert module.api_for(_OtherConfig()) == Refusal("config type is not a supported integration")


def test_subclass_of_a_registered_config_uses_its_factory(registry):
    class _CustomGitlab(GitlabConfig):
        pass

    assert isinstance(registry.api_for(_CustomGitlab(url="https://gitlab.example.com", token="t")), _FakeApi)


@pytest.mark.parametrize(
    "url",
    ["https://octo.ghe.com", "octo.ghe.com", "https://api.octo.ghe.com", "https://api.octo.ghe.com/"],
)
def test_ghe_cloud_api_origin_has_one_api_prefix(url):
    assert github_api_origin(url) == "https://api.octo.ghe.com"
