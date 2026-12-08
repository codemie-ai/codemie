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

"""Customer defaults declared on the config model and applied by one `build_config`.

The snapshots below were captured from the code that read `get_tool_default` at import time,
under the same customer config. They pin the `/tools/configs` entry and the `ConfigExtractor`
schema byte for byte.
"""

import importlib
import typing

import pytest

from codemie.configs.customer_config import customer_config
from codemie_tools.base.models import CredentialTypes

CUSTOMER_TOOL_DEFAULTS = {
    "jira": {
        "url": "https://jira.customer.example/",
        "url_placeholder": "https://jira.customer.example/browse",
        "cloud": True,
    }
}

JIRA_TOOLS_CONFIGS_SNAPSHOT = {
    'jiraconfig': {
        'class': 'codemie_tools.core.project_management.jira.models.JiraConfig',
        'input_files': {'description': '', 'type': 'array', 'default': None},
        'credential_type': {
            'description': '',
            '$ref': '#/$defs/CredentialTypes',
            'type': 'string',
            'default': 'Jira',
        },
        'url': {
            'description': 'URL to your Jira instance, e.g. https://jira.example.com/ or https://jira.example.com/jira/',
            'placeholder': 'https://jira.customer.example/browse',
            'type': 'string',
            'default': 'https://jira.customer.example/',
        },
        'username': {
            'description': 'Username/email for Jira (Required for Jira Cloud)',
            'placeholder': 'user@example.com',
            'type': 'string',
            'default': None,
        },
        'token': {
            'description': 'Personal Access Token for authentication.',
            'help': 'https://confluence.atlassian.com/enterprise/using-personal-access-tokens-1026032365.html',
            'placeholder': 'Token/ApiKey',
            'sensitive': True,
            'type': 'string',
            'default': '',
        },
        'cloud': {
            'description': 'Is this a Jira Cloud instance? Toggle on if using Atlassian Cloud',
            'type': 'boolean',
            'default': True,
        },
        'auth_type': {
            'description': "'pat' (default) or 'oauth' for Atlassian 3LO",
            'type': 'string',
            'default': 'pat',
        },
        'integration_id': {
            'description': 'Setting row id — used to resolve OAuth tokens',
            'type': 'string',
            'default': '',
        },
        'acting_user_id': {
            'description': 'Codemie user id whose per-user OAuth token to use',
            'type': 'string',
            'default': '',
        },
        'cloud_id': {
            'description': 'Atlassian cloud id for https://api.atlassian.com/ex/jira/{cloud_id}',
            'type': 'string',
            'default': '',
        },
    }
}

JIRA_EXTRACTOR_SCHEMA_SNAPSHOT = {
    'TOOL_NAME': {'type': typing.ClassVar[str], 'required': True},
    'credential_type': {'type': CredentialTypes, 'required': False},
    'url': {'type': str, 'required': True},
    'username': {'type': str, 'required': False},
    'token': {'type': str, 'required': True},
    'cloud': {'type': bool, 'required': False},
    'auth_type': {'type': str, 'required': True},
    'integration_id': {'type': str, 'required': True},
    'acting_user_id': {'type': str, 'required': True},
    'cloud_id': {'type': str, 'required': True},
}


@pytest.fixture
def jira_config_class(monkeypatch):
    """JiraConfig as built under a customer config with Jira defaults.

    The module is reloaded so a model that reads defaults at import time sees the patched
    config too; the original namespace is put back afterwards so other tests keep the same class.
    """
    monkeypatch.setattr(customer_config, "tool_defaults", CUSTOMER_TOOL_DEFAULTS)
    module = importlib.import_module("codemie_tools.core.project_management.jira.models")
    saved = dict(module.__dict__)
    importlib.reload(module)
    try:
        yield module.JiraConfig
    finally:
        module.__dict__.clear()
        module.__dict__.update(saved)


def test_tools_configs_jira_entry_matches_snapshot(jira_config_class):
    from codemie_tools.base.toolkit_provider import _process_config_class

    info, ok = _process_config_class(jira_config_class)

    assert ok is True
    assert info == JIRA_TOOLS_CONFIGS_SNAPSHOT
    assert list(info['jiraconfig']) == list(JIRA_TOOLS_CONFIGS_SNAPSHOT['jiraconfig'])
    assert list(info['jiraconfig']['url']) == list(JIRA_TOOLS_CONFIGS_SNAPSHOT['jiraconfig']['url'])


def test_config_extractor_jira_schema_matches_snapshot(jira_config_class):
    from codemie.service.tools.discovery.config_extractor import ToolConfigExtractor

    schema = ToolConfigExtractor.get_config_schema(jira_config_class)

    assert schema == JIRA_EXTRACTOR_SCHEMA_SNAPSHOT
    assert list(schema) == list(JIRA_EXTRACTOR_SCHEMA_SNAPSHOT)


def test_build_config_fills_customer_defaults(monkeypatch):
    from codemie.service.settings.config_builder import build_config
    from codemie_tools.core.project_management.jira.models import JiraConfig

    monkeypatch.setattr(customer_config, "tool_defaults", CUSTOMER_TOOL_DEFAULTS)

    config = build_config(JiraConfig, {})

    assert isinstance(config, JiraConfig)
    assert config.url == "https://jira.customer.example/"
    assert config.cloud is True


def test_build_config_keeps_supplied_values(monkeypatch):
    from codemie.service.settings.config_builder import build_config
    from codemie_tools.core.project_management.jira.models import JiraConfig

    monkeypatch.setattr(customer_config, "tool_defaults", CUSTOMER_TOOL_DEFAULTS)

    config = build_config(JiraConfig, {"url": "https://other.example/", "is_cloud": False})

    assert config.url == "https://other.example/"
    assert config.cloud is False


def test_build_config_without_customer_defaults_uses_model_defaults(monkeypatch):
    from codemie.service.settings.config_builder import build_config
    from codemie_tools.core.project_management.jira.models import JiraConfig

    monkeypatch.setattr(customer_config, "tool_defaults", {})

    config = build_config(JiraConfig, {})

    assert config.url == ""
    assert config.cloud is False


def test_jira_model_declares_defaults_as_data(monkeypatch):
    from codemie_tools.core.project_management.jira.models import JiraConfig

    monkeypatch.setattr(customer_config, "tool_defaults", CUSTOMER_TOOL_DEFAULTS)

    assert JiraConfig.CUSTOMER_DEFAULTS == {"url": "url", "cloud": "cloud"}
    assert JiraConfig.CUSTOMER_PLACEHOLDERS == {"url": "url_placeholder"}
    assert JiraConfig().url == ""


def test_schema_with_defaults_patches_default_and_placeholder(monkeypatch):
    from codemie.service.settings.config_builder import schema_with_defaults
    from codemie_tools.core.project_management.jira.models import JiraConfig

    monkeypatch.setattr(customer_config, "tool_defaults", CUSTOMER_TOOL_DEFAULTS)

    properties = schema_with_defaults(JiraConfig)["properties"]

    assert properties["url"]["default"] == "https://jira.customer.example/"
    assert properties["url"]["placeholder"] == "https://jira.customer.example/browse"
    assert properties["cloud"]["default"] is True


def test_build_config_for_model_without_declared_defaults():
    from codemie.service.settings.config_builder import build_config
    from codemie_tools.core.vcs.gitlab.models import GitlabConfig

    config = build_config(GitlabConfig, {"url": "https://gitlab.example.com", "token": "t"})

    assert isinstance(config, GitlabConfig)
    assert config.url == "https://gitlab.example.com"
