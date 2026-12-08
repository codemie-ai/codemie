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

import unittest
from unittest.mock import patch

from codemie_tools.core.project_management.jira.models import JiraConfig
from codemie_tools.core.project_management.jira.tools import GenericJiraIssueTool


class TestJiraConfig(unittest.TestCase):
    """Tests for the JiraConfig model."""

    def test_valid_config(self):
        """Test creating a valid JiraConfig."""
        config = JiraConfig(url="https://jira.example.com", token="abc123")
        assert config.url == "https://jira.example.com"
        assert config.token == "abc123"
        assert config.username is None
        assert config.cloud is False

    def test_valid_config_with_username(self):
        """Test creating a valid JiraConfig with username."""
        config = JiraConfig(url="https://jira.example.com", token="abc123", username="user")
        assert config.url == "https://jira.example.com"
        assert config.token == "abc123"
        assert config.username == "user"
        assert config.cloud is False

    def test_valid_config_with_cloud(self):
        """Test creating a valid JiraConfig with cloud flag."""
        config = JiraConfig(url="https://jira.example.com", token="abc123", cloud=True)
        assert config.url == "https://jira.example.com"
        assert config.token == "abc123"
        assert config.username is None
        assert config.cloud is True

    def test_is_cloud_conversion(self):
        """Test that is_cloud is converted to cloud."""
        config = JiraConfig.model_validate({"url": "https://jira.example.com", "token": "abc123", "is_cloud": True})
        assert config.cloud is True
        assert not hasattr(config, "is_cloud")

    @patch('codemie_tools.core.project_management.jira.tools.Jira')
    @patch('codemie_tools.core.project_management.jira.tools.validate_jira_creds')
    def test_empty_config(self, mock_validate, mock_jira_class):
        """An empty token has no credential plan: the core refuses it, so no client is built and nothing is sent."""
        from langchain_core.tools import ToolException

        config = JiraConfig(url="https://jira.example.com", token="", username=None)

        tool = GenericJiraIssueTool(config=config)
        with self.assertRaises(ToolException):
            tool.execute(method="GET", relative_url="/rest/api/2/issue/TEST-123")

        mock_jira_class.assert_not_called()


def test_jira_url_placeholder_default():
    from codemie.service.settings.config_builder import schema_with_defaults

    schema = schema_with_defaults(JiraConfig)
    assert (
        schema["properties"]["url"]["placeholder"]
        == "URL, e.g. https://jira.example.com/ or https://jira.example.com/jira/"
    )


def test_jira_url_default_url_override(monkeypatch):
    from codemie.configs.customer_config import customer_config

    monkeypatch.setattr(customer_config, "tool_defaults", {"jira": {"url": "https://my-jira.company.com/"}})
    assert customer_config.get_tool_default("jira", "url") == "https://my-jira.company.com/"


def test_jira_cloud_default_false():
    config = JiraConfig(url="https://jira.example.com", token="tok")
    assert config.cloud is False


def test_jira_is_cloud_tool_default_override(monkeypatch):
    from codemie.configs.customer_config import customer_config

    monkeypatch.setattr(customer_config, "tool_defaults", {"jira": {"cloud": True}})
    assert customer_config.get_tool_default("jira", "cloud") is True


def test_url_default_wired_to_tool_default():
    from codemie_tools.core.project_management.jira.models import JiraConfig
    from codemie.configs.customer_config import customer_config

    from codemie.service.settings.config_builder import build_config

    expected = customer_config.get_tool_default(JiraConfig.TOOL_NAME, "url") or ""
    assert build_config(JiraConfig, {}).url == expected
