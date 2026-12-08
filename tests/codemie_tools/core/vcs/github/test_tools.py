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

import json
from unittest.mock import MagicMock, patch

import pytest
import requests

from codemie_tools.core.vcs.github.models import GithubConfig
from codemie_tools.core.vcs.github.tools import GithubInput, GithubTool
from codemie_tools.core.vcs.github.tools_vars import GITHUB_TOOL


class TestGithubTool:
    def test_init(self):
        config = GithubConfig(token="ghp_123456")
        tool = GithubTool(config=config)

        assert tool.name == "github"
        assert "GitHub API" in tool.description
        assert tool.config == config
        assert tool.tokens_size_limit == 70_000

    @patch('codemie_tools.core.vcs.github.github_client.requests.request')
    def test_execute_with_dict_query(self, mock_request):
        # Setup
        config = GithubConfig(token="ghp_123456")
        tool = GithubTool(config=config)

        mock_response = MagicMock()
        mock_response.json.return_value = {"login": "testuser", "id": 12345}
        mock_request.return_value = mock_response

        query = {"method": "GET", "url": "https://api.github.com/user", "method_arguments": {}}

        # Execute
        result = tool.execute(query)

        # Assert
        mock_request.assert_called_once_with(
            method="GET",
            url="https://api.github.com/user",
            headers={"Accept": "application/vnd.github+json", "Authorization": "Bearer ghp_123456"},
            data=None,
            params=None,
        )
        assert result == {"login": "testuser", "id": 12345}

    @patch('codemie_tools.core.vcs.github.github_client.requests.request')
    def test_execute_with_string_query(self, mock_request):
        # Setup
        config = GithubConfig(token="ghp_123456")
        tool = GithubTool(config=config)

        mock_response = MagicMock()
        mock_response.json.return_value = {"login": "testuser", "id": 12345}
        mock_request.return_value = mock_response

        query = json.dumps({"method": "GET", "url": "https://api.github.com/user", "method_arguments": {}})

        # Execute
        result = tool.execute(query)

        # Assert
        mock_request.assert_called_once_with(
            method="GET",
            url="https://api.github.com/user",
            headers={"Accept": "application/vnd.github+json", "Authorization": "Bearer ghp_123456"},
            data=None,
            params=None,
        )
        assert result == {"login": "testuser", "id": 12345}

    @patch('codemie_tools.core.vcs.github.github_client.requests.request')
    def test_execute_with_custom_headers(self, mock_request):
        # Setup
        config = GithubConfig(token="ghp_123456")
        tool = GithubTool(config=config)

        mock_response = MagicMock()
        mock_response.json.return_value = {"login": "testuser", "id": 12345}
        mock_request.return_value = mock_response

        query = {
            "method": "GET",
            "url": "https://api.github.com/user",
            "method_arguments": {},
            "custom_headers": {"X-Custom-Header": "value"},
        }

        # Execute
        result = tool.execute(query)

        # Assert
        mock_request.assert_called_once_with(
            method="GET",
            url="https://api.github.com/user",
            headers={
                "Accept": "application/vnd.github+json",
                "X-Custom-Header": "value",
                "Authorization": "Bearer ghp_123456",
            },
            data=None,
            params=None,
        )
        assert result == {"login": "testuser", "id": 12345}

    def test_execute_with_invalid_json_string(self):
        # Setup
        config = GithubConfig(token="ghp_123456")
        tool = GithubTool(config=config)

        query = "invalid json"

        # Execute and Assert
        with pytest.raises(ValueError, match="Query must be a JSON string"):
            tool.execute(query)

    @patch('codemie_tools.core.vcs.github.github_client.requests.request')
    def test_file_response_handler_decorator(self, mock_request):
        # Setup
        config = GithubConfig(token="ghp_123456")
        tool = GithubTool(config=config)

        # Create a response that looks like a file
        mock_response = MagicMock()
        mock_response.json.return_value = {"content": "base64content", "encoding": "base64"}
        mock_request.return_value = mock_response

        query = {
            "method": "GET",
            "url": "https://api.github.com/repos/owner/repo/contents/file.py",
            "method_arguments": {},
        }

        # Execute - the file_response_handler decorator should be applied automatically
        result = tool.execute(query)

        # Assert
        # Just verify the response was returned correctly
        assert result == {"content": "base64content", "encoding": "base64"}

    @patch('codemie_tools.core.vcs.github.github_client.requests.request')
    def test_get_request_passes_method_arguments_as_url_params(self, mock_request):
        """GET requests must pass method_arguments as URL params, not request body.

        Regression: /search/issues returned 422 because q= was sent in the body
        instead of the URL query string.
        """
        config = GithubConfig(token="ghp_123456")
        tool = GithubTool(config=config)

        mock_response = MagicMock()
        mock_response.json.return_value = {"total_count": 1, "items": []}
        mock_request.return_value = mock_response

        query = {
            "method": "GET",
            "url": "https://api.github.com/search/issues",
            "method_arguments": {"q": "test"},
        }

        result = tool.execute(query)

        mock_request.assert_called_once_with(
            method="GET",
            url="https://api.github.com/search/issues",
            headers={"Accept": "application/vnd.github+json", "Authorization": "Bearer ghp_123456"},
            data=None,
            params={"q": "test"},
        )
        assert result == {"total_count": 1, "items": []}

    @patch('codemie_tools.core.vcs.github.github_client.requests.request')
    def test_post_request_passes_method_arguments_as_json_body(self, mock_request):
        """POST requests must pass method_arguments as JSON body, not URL params."""
        config = GithubConfig(token="ghp_123456")
        tool = GithubTool(config=config)

        mock_response = MagicMock()
        mock_response.json.return_value = {"number": 1, "title": "Bug"}
        mock_request.return_value = mock_response

        query = {
            "method": "POST",
            "url": "https://api.github.com/repos/owner/repo/issues",
            "method_arguments": {"title": "Bug", "body": "Description"},
        }

        result = tool.execute(query)

        mock_request.assert_called_once_with(
            method="POST",
            url="https://api.github.com/repos/owner/repo/issues",
            headers={"Accept": "application/vnd.github+json", "Authorization": "Bearer ghp_123456"},
            data=json.dumps({"title": "Bug", "body": "Description"}),
            params=None,
        )
        assert result == {"number": 1, "title": "Bug"}

    @patch('codemie_tools.core.vcs.github.github_client.requests.request')
    def test_execute_with_request_error(self, mock_request):
        # Setup
        config = GithubConfig(token="ghp_123456")
        tool = GithubTool(config=config)

        # Mock request to raise an exception
        mock_request.side_effect = requests.RequestException("Connection error")

        query = {"method": "GET", "url": "https://api.github.com/user", "method_arguments": {}}

        # Execute and Assert - now wrapped in ToolException by GithubClient
        from langchain_core.tools import ToolException

        with pytest.raises(ToolException, match="Failed to connect to GitHub API"):
            tool.execute(query)


class TestGithubToolForTheConfiguration:
    @pytest.mark.parametrize(
        ("config_url", "api_base"),
        [
            ("https://ghe.corp.com", "https://ghe.corp.com/api/v3"),
            ("ghe.corp.com", "https://ghe.corp.com/api/v3"),
            ("https://tenant.ghe.com", "https://api.tenant.ghe.com"),
        ],
    )
    def test_description_and_query_field_name_the_configured_api(self, config_url, api_base):
        tool = GithubTool(config=GithubConfig(token="t", url=config_url))
        query_text = tool.args_schema.model_fields["query"].description

        assert api_base in tool.description
        assert api_base in query_text
        assert "api.github.com" not in tool.description
        assert "api.github.com" not in query_text

    def test_default_config_keeps_the_github_com_text(self):
        tool = GithubTool(config=GithubConfig(token="t"))

        assert tool.description == GITHUB_TOOL.description
        assert tool.args_schema is GithubInput

    def test_tools_of_different_configs_keep_their_own_text(self):
        ghe = GithubTool(config=GithubConfig(token="t", url="https://ghe.corp.com"))
        cloud = GithubTool(config=GithubConfig(token="t", url="https://tenant.ghe.com"))
        default = GithubTool(config=GithubConfig(token="t"))

        assert "https://ghe.corp.com/api/v3" in ghe.description
        assert "https://api.tenant.ghe.com" in cloud.description
        assert "api.github.com" in default.description
        assert "https://ghe.corp.com/api/v3" in ghe.args_schema.model_fields["query"].description
        assert "https://api.tenant.ghe.com" in cloud.args_schema.model_fields["query"].description
        assert "api.github.com" in GithubInput.model_fields["query"].description
        assert set(GithubInput.model_fields) == {"query"}

    def test_unresolvable_config_keeps_the_generic_text_and_schema(self):
        tool = GithubTool(config=GithubConfig(token="t", url="https://user@ghe.corp.com:bad"))

        assert tool.description == GITHUB_TOOL.description
        assert tool.args_schema is GithubInput
