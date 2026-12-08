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

"""GenericJiraIssueTool is an adapter of the integration core: origin, safety and credential come from the Api."""

from unittest.mock import patch

import pytest
from langchain_core.tools import ToolException

from codemie_tools.core.project_management.jira.models import JiraConfig
from codemie_tools.core.project_management.jira.tools import GenericJiraIssueTool

TOOLS = "codemie_tools.core.project_management.jira.tools"


@pytest.fixture
def jira_tool(jira_config, mock_jira):
    with patch(f"{TOOLS}.validate_jira_creds"):
        tool = GenericJiraIssueTool(config=jira_config)
        tool.jira = mock_jira
        return tool


def _args(url: str, method: str = "POST") -> dict:
    return {"method": method, "relative_url": url}


@pytest.mark.parametrize(
    "url",
    [
        "https://evil.example.com/rest/api/2/myself",
        "https://jira.example.com@evil.example.com/rest/api/2/myself",
        "https://user:pass@jira.example.com/rest/api/2/myself",
        "http://jira.example.com/rest/api/2/myself",
    ],
)
def test_foreign_or_userinfo_absolute_url_is_refused(jira_tool, mock_jira, url):
    with pytest.raises(ToolException):
        jira_tool.execute("GET", url)

    mock_jira.request.assert_not_called()


_ESCAPING_PATHS = [
    "/../sibling",
    "/rest/../../sibling",
    "/rest/%2e%2e/sibling",
    "/rest/%2E%2E/sibling",
    "/rest/api;x=1/myself",
    "/rest/a%2fb",
    "/rest/a%5Cb",
]


@pytest.mark.parametrize("path", _ESCAPING_PATHS)
@pytest.mark.parametrize("form", ["absolute", "relative"])
def test_path_leaving_the_base_is_refused(jira_tool, mock_jira, path, form):
    url = f"https://jira.example.com{path}" if form == "absolute" else path
    with pytest.raises(ToolException):
        jira_tool.execute("GET", url)

    mock_jira.request.assert_not_called()
    assert jira_tool.is_safe(_args(url, "GET")) is False


@pytest.mark.parametrize("form", ["absolute", "relative"])
def test_normal_path_with_escape_and_query_is_sent_as_checked(jira_tool, mock_jira, form):
    mock_jira.request.return_value.status_code = 200
    mock_jira.request.return_value.reason = "OK"
    mock_jira.request.return_value.text = "{}"
    path = "/rest/api/2/search%20x?jql=a%2fb&x=1"
    url = f"https://jira.example.com{path}" if form == "absolute" else path

    jira_tool.execute("GET", url)

    assert mock_jira.request.call_args.kwargs["path"] == path


def test_relative_url_is_rebuilt_from_its_checked_path(jira_tool, mock_jira):
    mock_jira.request.return_value.status_code = 200
    mock_jira.request.return_value.reason = "OK"
    mock_jira.request.return_value.text = "{}"

    jira_tool.execute("GET", "rest/api/2/myself?x=1")

    assert mock_jira.request.call_args.kwargs["path"] == "/rest/api/2/myself?x=1"


def test_oauth_setting_stays_exempt_from_the_path_check(mock_jira):
    config = JiraConfig(url="", auth_type="oauth", integration_id="s", acting_user_id="u", cloud=True)
    tool = GenericJiraIssueTool(config=config)
    tool.jira = mock_jira

    assert tool.is_safe(_args("/rest/api/3/search/../issue", "GET")) is True


def test_same_origin_absolute_url_is_sent_as_a_relative_path(jira_tool, mock_jira):
    mock_jira.request.return_value.status_code = 200
    mock_jira.request.return_value.reason = "OK"
    mock_jira.request.return_value.text = "{}"

    jira_tool.execute("GET", "HTTPS://Jira.Example.com:443/rest/api/2/myself?x=1")

    assert mock_jira.request.call_args.kwargs["path"] == "/rest/api/2/myself?x=1"


def test_oauth_setting_keeps_its_own_handling_of_absolute_urls(mock_jira):
    config = JiraConfig(url="", auth_type="oauth", integration_id="s", acting_user_id="u", cloud=True)
    tool = GenericJiraIssueTool(config=config)
    tool.jira = mock_jira
    mock_jira.request.return_value.status_code = 200
    mock_jira.request.return_value.reason = "OK"
    mock_jira.request.return_value.text = "{}"

    tool.execute("GET", "https://api.atlassian.com/ex/jira/abc/rest/api/3/myself")

    mock_jira.request.assert_called_once()
    assert tool.is_safe(_args("/rest/api/3/myself", "GET")) is True


def _oauth_tool(mock_jira, url: str = "") -> GenericJiraIssueTool:
    config = JiraConfig(url=url, auth_type="oauth", integration_id="s", acting_user_id="u", cloud=True)
    tool = GenericJiraIssueTool(config=config)
    tool.jira = mock_jira
    return tool


@pytest.mark.parametrize("config_url", ["", "https://acme.atlassian.net"])
@pytest.mark.parametrize(
    ("url", "method", "safe"),
    [
        ("/rest/api/3/search/jql", "POST", False),
        ("rest/api/3/search", "POST", False),
        ("https://api.atlassian.com/ex/jira/abc/rest/api/3/search/jql", "POST", False),
        ("/rest/api/3/issue", "POST", False),
        ("/rest/api/3//search/jql", "POST", False),
        ("/rest/api/3/search/../issue", "POST", False),
        ("https://acme.atlassian.net/rest/api/3/search/jql", "POST", False),
        ("https://api.atlassian.com/ex/jira/abc/rest/api/3//search/jql", "POST", False),
        ("https://api.atlassian.com/ex/jira/abc/rest/api/3/issue/X-1", "GET", True),
    ],
)
def test_oauth_setting_is_safe_by_method_only(mock_jira, config_url, url, method, safe):
    """A 3LO setting is exempt from the origin check only; safety is the HTTP method (GET, HEAD, OPTIONS), as on main."""
    assert _oauth_tool(mock_jira, config_url).is_safe(_args(url, method)) is safe


def test_oauth_search_post_writes_nothing(mock_jira):
    """A 3LO JQL search records no written refs, though it is not safe: its results are not writes."""
    output = "HTTP: POST /rest/api/3/search/jql -> 200 OK " + '{"issues": [{"key": "PROJ-1"}]}'

    assert _oauth_tool(mock_jira).written_refs(_args("/rest/api/3/search/jql"), output) == ()


@pytest.mark.parametrize("url", ["rest/api/2/search", "/rest/api/latest/search/jql?x=1", "/rest/api/3/search"])
def test_post_on_the_canonical_search_path_needs_confirmation_and_writes_nothing(jira_tool, url):
    assert jira_tool.is_safe(_args(url)) is False
    assert jira_tool.written_refs(_args(url), 'HTTP: POST x -> 200 OK {"issues": [{"key": "PROJ-1"}]}') == ()


@pytest.mark.parametrize("method", ["HEAD", "OPTIONS", "get"])
def test_read_methods_are_safe(jira_tool, method):
    assert jira_tool.is_safe(_args("/rest/api/2/myself", method)) is True


@pytest.mark.parametrize(
    "url",
    [
        "/rest/api/2/search/../issue",
        "/rest/api/2/%73earch",
        "/rest/api/2/search;x=1",
        "/rest/api/2//search",
        "/rest/api/2/search/",
    ],
)
def test_post_off_the_canonical_search_path_is_a_write(jira_tool, url):
    assert jira_tool.is_safe(_args(url)) is False


@pytest.mark.parametrize(
    "url",
    [
        "rest/api/2/search/../issue",
        "/rest/api/2/%73earch",
        "/rest/api/2/search;x=1",
        "/rest/api/2//search",
    ],
)
def test_written_refs_does_not_report_a_disguised_search_as_writing_nothing(jira_tool, url):
    assert jira_tool.written_refs(_args(url), "HTTP: POST x -> 200 OK {}") != ()


def test_server_client_takes_the_bearer_token_of_the_plan(jira_config, mock_jira):
    with patch(f"{TOOLS}.Jira") as jira_cls, patch(f"{TOOLS}.validate_jira_creds"):
        GenericJiraIssueTool(config=jira_config)._ensure_client()

    kwargs = jira_cls.call_args.kwargs
    assert kwargs["token"] == "abc123"
    assert kwargs["password"] is None
    assert kwargs["cloud"] is False


def test_cloud_client_takes_username_and_token_of_the_plan(jira_cloud_config, mock_jira):
    with patch(f"{TOOLS}.Jira") as jira_cls, patch(f"{TOOLS}.validate_jira_creds"):
        GenericJiraIssueTool(config=jira_cloud_config)._ensure_client()

    kwargs = jira_cls.call_args.kwargs
    assert kwargs["username"] == "user@example.com"
    assert kwargs["password"] == "abc123"
    assert kwargs["token"] is None
    assert kwargs["cloud"] is True


def test_cloud_without_username_has_no_credential(mock_jira):
    config = JiraConfig(url="https://jira.example.com", token="abc123", cloud=True)

    with patch(f"{TOOLS}.validate_jira_creds"), pytest.raises(ToolException):
        GenericJiraIssueTool(config=config)._ensure_client()
