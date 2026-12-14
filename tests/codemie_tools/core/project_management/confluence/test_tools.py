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

from unittest.mock import MagicMock, patch

import pytest
from langchain_core.tools import ToolException

from codemie.configs import config
from codemie_tools.core.project_management.confluence.tools import GenericConfluenceTool, CONFLUENCE_TEST_URL

WORKFLOW_SOURCE = "workflow limit_tool_output_tokens"


class TestGenericConfluenceTool:
    @patch('codemie_tools.core.project_management.confluence.tools.Confluence')
    def test_init(self, mock_confluence_class, confluence_config):
        tool = GenericConfluenceTool(config=confluence_config)
        assert tool.config == confluence_config
        assert tool.name == "generic_confluence_tool"
        assert "Confluence" in tool.description

    @patch('codemie_tools.core.project_management.confluence.tools.Confluence')
    @patch('codemie_tools.core.project_management.confluence.tools.validate_creds')
    def test_execute_get_request(
        self, mock_validate_creds, mock_confluence_class, confluence_config, mock_confluence_response
    ):
        # Setup
        mock_confluence_instance = MagicMock()
        mock_confluence_instance.request.return_value = mock_confluence_response
        mock_confluence_class.return_value = mock_confluence_instance

        tool = GenericConfluenceTool(config=confluence_config)

        # Execute
        response = tool.execute(
            method="GET", relative_url="/rest/api/content/12345", params='{"expand": "body.storage"}'
        )

        # Assert
        mock_confluence_class.assert_called_once_with(
            url=confluence_config.url,
            username=confluence_config.username,
            token=confluence_config.token,
            password=None,
            cloud=confluence_config.cloud,
        )
        mock_validate_creds.assert_called_once_with(
            mock_confluence_instance,
            cloud=confluence_config.cloud,
            token=confluence_config.token,
            username=confluence_config.username,
        )
        mock_confluence_instance.request.assert_called_once()
        assert "HTTP: GET/rest/api/content/12345 -> 200OK" in response

    @patch('codemie_tools.core.project_management.confluence.tools.Confluence')
    @patch('codemie_tools.core.project_management.confluence.tools.validate_creds')
    def test_execute_post_request(
        self, mock_validate_creds, mock_confluence_class, confluence_config, mock_confluence_response
    ):
        # Setup
        mock_confluence_instance = MagicMock()
        mock_confluence_instance.request.return_value = mock_confluence_response
        mock_confluence_class.return_value = mock_confluence_instance

        tool = GenericConfluenceTool(config=confluence_config)

        # Execute
        response = tool.execute(
            method="POST",
            relative_url="/rest/api/content",
            params='{"title": "New Page", "space": {"key": "TEST"}, "body": {"storage": {"value": "Test content", "representation": "storage"}}}',
        )

        # Assert
        mock_confluence_class.assert_called_once()
        mock_validate_creds.assert_called_once()
        mock_confluence_instance.request.assert_called_once()
        assert "HTTP: POST/rest/api/content -> 200OK" in response

    @patch('codemie_tools.core.project_management.confluence.tools.Confluence')
    @patch('codemie_tools.core.project_management.confluence.tools.validate_creds')
    @patch('codemie_tools.core.project_management.confluence.tools.prepare_page_payload')
    def test_execute_post_with_markdown(
        self,
        mock_prepare_payload,
        mock_validate_creds,
        mock_confluence_class,
        confluence_config,
        mock_confluence_response,
    ):
        # Setup
        mock_confluence_instance = MagicMock()
        mock_confluence_instance.request.return_value = mock_confluence_response
        mock_confluence_class.return_value = mock_confluence_instance
        mock_prepare_payload.return_value = {"converted": "payload"}

        tool = GenericConfluenceTool(config=confluence_config)

        # Execute
        response = tool.execute(
            method="POST",
            relative_url="/rest/api/content",
            params='{"title": "New Page", "body": {"storage": {"value": "# Test", "representation": "storage"}}}',
            is_markdown=True,
        )

        # Assert
        mock_confluence_class.assert_called_once()
        mock_validate_creds.assert_called_once()
        mock_prepare_payload.assert_called_once()
        mock_confluence_instance.request.assert_called_once()
        assert "HTTP: POST/rest/api/content -> 200OK" in response

    @patch('codemie_tools.core.project_management.confluence.tools.Confluence')
    @patch('codemie_tools.core.project_management.confluence.tools.validate_creds')
    def test_process_search_response_page(self, mock_validate_creds, mock_confluence_class, confluence_config):
        # Setup
        mock_response = MagicMock()
        mock_response.text = "<h1>Test Page</h1><p>This is a test page</p>"

        tool = GenericConfluenceTool(config=confluence_config)
        tool.tokens_size_limit = 100000
        tool.tokens_size_limit_source = WORKFLOW_SOURCE

        # Execute
        result = tool.process_search_response("/rest/api/content/12345", mock_response)

        # Assert
        assert "# Test Page" in result
        assert "This is a test page" in result
        assert tool.tokens_size_limit == 100000

    @patch('codemie_tools.core.project_management.confluence.tools.Confluence')
    @patch('codemie_tools.core.project_management.confluence.tools.validate_creds')
    def test_process_search_response_non_page(self, mock_validate_creds, mock_confluence_class, confluence_config):
        # Setup
        mock_response = MagicMock()
        mock_response.text = '{"results": [{"id": "12345", "title": "Test Page"}]}'

        tool = GenericConfluenceTool(config=confluence_config)

        # Execute
        result = tool.process_search_response("/rest/api/content/search", mock_response)

        # Assert
        assert result == '{"results": [{"id": "12345", "title": "Test Page"}]}'

    @patch('codemie_tools.core.project_management.confluence.tools.Confluence')
    @patch('codemie_tools.core.project_management.confluence.tools.validate_creds')
    def test_healthcheck_success(self, mock_validate_creds, mock_confluence_class, confluence_config):
        # Setup
        mock_confluence_instance = MagicMock()
        mock_response = MagicMock()
        mock_response.status_code = 200
        mock_response.text = '{"type": "known", "username": "testuser"}'
        mock_confluence_instance.request.return_value = mock_response
        mock_confluence_class.return_value = mock_confluence_instance

        tool = GenericConfluenceTool(config=confluence_config)

        # This should not raise an exception
        tool._healthcheck()

        # Assert
        mock_confluence_instance.request.assert_called_once_with(
            method="GET", path=CONFLUENCE_TEST_URL, params={}, advanced_mode=True
        )

    @patch('codemie_tools.core.project_management.confluence.tools.Confluence')
    @patch('codemie_tools.core.project_management.confluence.tools.validate_creds')
    def test_healthcheck_failure_unauthorized(self, mock_validate_creds, mock_confluence_class, confluence_config):
        # Setup
        mock_confluence_instance = MagicMock()
        mock_response = MagicMock()
        mock_response.status_code = 401
        mock_response.text = '{"error": "Unauthorized"}'
        mock_confluence_instance.request.return_value = mock_response
        mock_confluence_class.return_value = mock_confluence_instance

        tool = GenericConfluenceTool(config=confluence_config)

        # Execute and Assert
        with pytest.raises(AssertionError, match="Access denied"):
            tool._healthcheck()

    @patch('codemie_tools.core.project_management.confluence.tools.Confluence')
    @patch('codemie_tools.core.project_management.confluence.tools.validate_creds')
    def test_healthcheck_failure_html_response(self, mock_validate_creds, mock_confluence_class, confluence_config):
        # Setup
        mock_confluence_instance = MagicMock()
        mock_response = MagicMock()
        mock_response.status_code = 200
        mock_response.text = '<html><body>Login required</body></html>'
        mock_confluence_instance.request.return_value = mock_response
        mock_confluence_class.return_value = mock_confluence_instance

        tool = GenericConfluenceTool(config=confluence_config)

        # Execute and Assert
        with pytest.raises(AssertionError, match="Access denied"):
            tool._healthcheck()

    @patch('codemie_tools.core.project_management.confluence.tools.Confluence')
    @patch('codemie_tools.core.project_management.confluence.tools.validate_creds')
    def test_healthcheck_failure_error_json(self, mock_validate_creds, mock_confluence_class, confluence_config):
        # Setup
        mock_confluence_instance = MagicMock()
        mock_response = MagicMock()
        mock_response.status_code = 200
        mock_response.text = '{"message": "Authentication failed"}'
        mock_confluence_instance.request.return_value = mock_response
        mock_confluence_class.return_value = mock_confluence_instance

        tool = GenericConfluenceTool(config=confluence_config)

        # Execute and Assert
        with pytest.raises(AssertionError, match="Access denied"):
            tool._healthcheck()


def _page_response(approx_tokens: int) -> MagicMock:
    response = MagicMock()
    response.status_code = 200
    response.reason = "OK"
    response.text = "<h1>Big Page</h1><p>" + "alpha beta gamma delta " * (approx_tokens // 4) + "</p>"
    return response


def _search_response(approx_tokens: int) -> MagicMock:
    response = MagicMock()
    response.status_code = 200
    response.reason = "OK"
    response.text = '{"results": [' + '{"title": "alpha beta gamma delta"},' * (approx_tokens // 8) + "{}]}"
    return response


@pytest.fixture
def confluence_client():
    with (
        patch('codemie_tools.core.project_management.confluence.tools.Confluence') as confluence_class,
        patch('codemie_tools.core.project_management.confluence.tools.validate_creds'),
    ):
        yield confluence_class.return_value


class TestConfluenceOutputLimit:
    PAGE_URL = "/rest/api/content/12345"
    SEARCH_URL = "/rest/api/content/search"

    def test_default_limit_is_the_shared_tool_default(self, confluence_config):
        tool = GenericConfluenceTool(config=confluence_config)

        assert tool.tokens_size_limit == config.TOOL_TOKENS_SIZE_LIMIT
        assert tool.tokens_size_limit_source == "tool default"

    def test_unconfigured_non_page_output_keeps_the_shared_default(self, confluence_client, confluence_config):
        confluence_client.request.return_value = _search_response(25000)
        tool = GenericConfluenceTool(config=confluence_config)

        result = tool._run(method="GET", relative_url=self.SEARCH_URL, params="{}")

        assert "Tool output is truncated." not in result
        assert "INCOMPLETE" not in result

    def test_unconfigured_non_page_output_truncates_at_the_shared_default(self, confluence_client, confluence_config):
        confluence_client.request.return_value = _search_response(config.TOOL_TOKENS_SIZE_LIMIT + 5000)
        tool = GenericConfluenceTool(config=confluence_config)

        result = tool._run(method="GET", relative_url=self.SEARCH_URL, params="{}")

        assert f"limit of {config.TOOL_TOKENS_SIZE_LIMIT} tokens" in result

    def test_unconfigured_page_read_does_not_cap_later_non_page_reads(self, confluence_client, confluence_config):
        tool = GenericConfluenceTool(config=confluence_config)

        confluence_client.request.return_value = _page_response(25000)
        tool._run(method="GET", relative_url=self.PAGE_URL, params="{}")
        confluence_client.request.return_value = _search_response(25000)
        result = tool._run(method="GET", relative_url=self.SEARCH_URL, params="{}")

        assert tool.tokens_size_limit == config.TOOL_TOKENS_SIZE_LIMIT
        assert "Tool output is truncated." not in result

    def test_configured_limit_below_page_cap_applies_to_page_read(self, confluence_client, confluence_config):
        confluence_client.request.return_value = _page_response(25000)
        tool = GenericConfluenceTool(config=confluence_config)
        tool.tokens_size_limit = 5000
        tool.tokens_size_limit_source = WORKFLOW_SOURCE

        result = tool._run(method="GET", relative_url=self.PAGE_URL, params="{}")

        assert "limit of 5000 tokens" in result
        assert WORKFLOW_SOURCE in result

    def test_configured_limit_equal_to_shared_default_is_not_capped_for_page_read(
        self, confluence_client, confluence_config
    ):
        confluence_client.request.return_value = _page_response(25000)
        tool = GenericConfluenceTool(config=confluence_config)
        tool.tokens_size_limit = config.TOOL_TOKENS_SIZE_LIMIT
        tool.tokens_size_limit_source = WORKFLOW_SOURCE

        result = tool._run(method="GET", relative_url=self.PAGE_URL, params="{}")

        assert "Tool output is truncated." not in result

    def test_configured_limit_applies_to_non_page_output(self, confluence_client, confluence_config):
        confluence_client.request.return_value = _search_response(8000)
        tool = GenericConfluenceTool(config=confluence_config)
        tool.tokens_size_limit = 3000
        tool.tokens_size_limit_source = WORKFLOW_SOURCE

        result = tool._run(method="GET", relative_url=self.SEARCH_URL, params="{}")

        assert "limit of 3000 tokens" in result

    def test_configured_limit_survives_page_get(self, confluence_client, confluence_config):
        confluence_client.request.return_value = _page_response(1000)
        tool = GenericConfluenceTool(config=confluence_config)
        tool.tokens_size_limit = 100000
        tool.tokens_size_limit_source = WORKFLOW_SOURCE

        tool.execute(method="GET", relative_url=self.PAGE_URL, params="{}")

        assert tool.tokens_size_limit == 100000

    def test_page_larger_than_default_is_returned_in_full_under_configured_limit(
        self, confluence_client, confluence_config
    ):
        confluence_client.request.return_value = _page_response(25000)
        tool = GenericConfluenceTool(config=confluence_config)
        tool.tokens_size_limit = 100000
        tool.tokens_size_limit_source = WORKFLOW_SOURCE
        assert tool.calculate_tokens_count(markdownify_text(confluence_client.request.return_value.text)) > 20000

        result = tool._run(method="GET", relative_url=self.PAGE_URL, params="{}")

        assert "truncated" not in result
        assert "INCOMPLETE" not in result

    def test_unconfigured_limit_still_truncates_large_page_at_20000(self, confluence_client, confluence_config):
        confluence_client.request.return_value = _page_response(25000)
        tool = GenericConfluenceTool(config=confluence_config)

        result = tool._run(method="GET", relative_url=self.PAGE_URL, params="{}")

        assert "Tool output is truncated." in result
        assert "20000 tokens" in result
        assert "tool default" in result

    def test_page_get_then_non_page_get_leaves_limit_unchanged(self, confluence_client, confluence_config):
        tool = GenericConfluenceTool(config=confluence_config)
        tool.tokens_size_limit = 70000
        non_page = MagicMock(status_code=200, reason="OK", text='{"results": []}')

        confluence_client.request.return_value = _page_response(1000)
        tool.execute(method="GET", relative_url=self.PAGE_URL, params="{}")
        confluence_client.request.return_value = non_page
        tool.execute(method="GET", relative_url="/rest/api/search", params="{}")

        assert tool.tokens_size_limit == 70000

    @pytest.mark.parametrize("approx_tokens", [21000, 30000, 45000])
    def test_several_large_pages_are_returned_in_full_under_100000_limit(
        self, confluence_client, confluence_config, approx_tokens
    ):
        confluence_client.request.return_value = _page_response(approx_tokens)
        tool = GenericConfluenceTool(config=confluence_config)
        tool.tokens_size_limit = 100000
        tool.tokens_size_limit_source = WORKFLOW_SOURCE

        result = tool._run(method="GET", relative_url=self.PAGE_URL, params="{}")

        assert "Tool output is truncated." not in result
        assert result.count("alpha beta gamma delta") >= (approx_tokens // 4) - 1

    def test_script_path_returns_raw_output(self, confluence_client, confluence_config):
        confluence_client.request.return_value = _page_response(25000)
        tool = GenericConfluenceTool(config=confluence_config)

        result = tool.run_for_script({"method": "GET", "relative_url": self.PAGE_URL, "params": "{}"})

        assert "Tool output is truncated." not in str(result)
        assert "alpha beta gamma delta" in str(result)
        assert tool.tokens_size_limit == config.TOOL_TOKENS_SIZE_LIMIT


def markdownify_text(html: str) -> str:
    from markdownify import markdownify

    return markdownify(html, heading_style="ATX")


URL_ONLY_MSG = "Confluence URL is required. You should provide Confluence credentials in 'Integrations'."
URL_AND_CREDS_MSG = "Confluence URL and credentials are missing. You should provide them in 'Integrations'."


class TestConfluenceHealthcheckAndPerformValidation:
    """The Integrations test (_healthcheck) keeps the origin/main URL-only check; _perform checks credentials."""

    @staticmethod
    def _config(**overrides):
        from codemie_tools.core.project_management.confluence.models import ConfluenceConfig

        values = {"url": "https://confluence.example.com", "token": "abc123", "username": "testuser", "cloud": False}
        values.update(overrides)
        return ConfluenceConfig(**values)

    @staticmethod
    def _client(mock_confluence_class):
        """Each Confluence(...) call returns a client whose url is the one passed in, and whose GET succeeds."""
        created = []

        def build(**kwargs):
            instance = MagicMock()
            instance.url = kwargs.get("url")
            instance.request.return_value = MagicMock(status_code=200, text='{"type": "known", "username": "testuser"}')
            created.append(instance)
            return instance

        mock_confluence_class.side_effect = build
        return created

    @patch('codemie_tools.core.project_management.confluence.tools.Confluence')
    def test_healthcheck_empty_url_raises_origin_main_url_message(self, mock_confluence_class):
        created = self._client(mock_confluence_class)
        tool = GenericConfluenceTool(config=self._config(url=""))

        with pytest.raises(ToolException) as exc:
            tool._healthcheck()

        assert str(exc.value) == URL_ONLY_MSG
        created[0].request.assert_not_called()

    @patch('codemie_tools.core.project_management.confluence.tools.Confluence')
    def test_healthcheck_with_url_and_empty_token_proceeds_to_connectivity_check(self, mock_confluence_class):
        # origin/main behaviour: the token is not checked locally; the request decides.
        created = self._client(mock_confluence_class)
        tool = GenericConfluenceTool(config=self._config(token=""))

        tool._healthcheck()

        created[0].request.assert_called_once_with(
            method="GET", path=CONFLUENCE_TEST_URL, params={}, advanced_mode=True
        )

    @patch('codemie_tools.core.project_management.confluence.tools.Confluence')
    def test_perform_empty_url_and_no_credentials_raises_combined_message(self, mock_confluence_class):
        self._client(mock_confluence_class)
        tool = GenericConfluenceTool(config=self._config(url="", token="", username=""))

        with pytest.raises(ToolException) as exc:
            tool._perform("GET", "/rest/api/content/1", "", False)

        assert str(exc.value) == URL_AND_CREDS_MSG

    @patch('codemie_tools.core.project_management.confluence.tools.Confluence')
    def test_perform_empty_url_with_credentials_raises_url_message(self, mock_confluence_class):
        self._client(mock_confluence_class)
        tool = GenericConfluenceTool(config=self._config(url=""))

        with pytest.raises(ToolException) as exc:
            tool._perform("GET", "/rest/api/content/1", "", False)

        assert str(exc.value) == URL_ONLY_MSG
