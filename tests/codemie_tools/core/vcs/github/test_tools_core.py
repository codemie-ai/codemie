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
"""GithubTool is an adapter of the integration core: origin, safety and the PAT credential come from the Api."""

from unittest.mock import MagicMock, patch

import pytest
from langchain_core.tools import ToolException

from codemie_integrations.registry import api_for
from codemie_integrations.values import Origin
from codemie_tools.core.vcs.github import tools as github_tools
from codemie_tools.core.vcs.github.models import GithubConfig
from codemie_tools.core.vcs.github.tools import GithubTool

REQUEST = "codemie_tools.core.vcs.github.github_client.requests.request"
MINT = "codemie_tools.core.vcs.github.github_client.GithubClient._get_github_app_token"


def _query(url: str, method: str = "GET") -> dict:
    return {"method": method, "url": url, "method_arguments": {}}


def _app_config(**kwargs) -> GithubConfig:
    return GithubConfig(app_id=123, private_key="key", installation_id=1, **kwargs)


@pytest.fixture
def ok_response():
    response = MagicMock()
    response.status_code = 200
    response.json.return_value = {"ok": True}
    return response


@pytest.mark.parametrize(
    "url",
    [
        "https://evil.com/user",
        "https://api.github.com.evil.com/user",
        "http://api.github.com/user",
        "https://api.github.com:8443/user",
        "https://token@api.github.com/user",
    ],
)
@patch(REQUEST)
def test_pat_request_to_a_foreign_origin_is_refused(mock_request, url):
    tool = GithubTool(config=GithubConfig(token="ghp_secret"))

    with pytest.raises(ToolException):
        tool.execute(_query(url))

    mock_request.assert_not_called()


@patch(REQUEST)
@patch(MINT)
def test_github_app_request_to_a_foreign_origin_is_refused_before_minting(mint, mock_request):
    tool = GithubTool(config=_app_config())

    with pytest.raises(ToolException):
        tool.execute(_query("https://evil.com/user"))

    mint.assert_not_called()
    mock_request.assert_not_called()


@patch(REQUEST)
def test_ghe_cloud_api_origin_is_served(mock_request, ok_response):
    mock_request.return_value = ok_response
    tool = GithubTool(config=GithubConfig(token="ghp_secret", url="https://acme.ghe.com"))

    tool.execute(_query("https://api.acme.ghe.com/user"))

    assert mock_request.call_args.kwargs["headers"]["Authorization"] == "Bearer ghp_secret"


@patch(REQUEST)
@patch(MINT, return_value="ghs_minted")
def test_github_app_falls_back_to_minting_an_installation_token(mint, mock_request, ok_response):
    mock_request.return_value = ok_response
    tool = GithubTool(config=_app_config())

    tool.execute(_query("https://api.github.com/user"))

    mint.assert_called_once()
    assert mock_request.call_args.kwargs["headers"]["Authorization"] == "Bearer ghs_minted"


@patch(REQUEST)
def test_pat_header_comes_from_the_plan_and_cannot_be_overridden(mock_request, ok_response):
    mock_request.return_value = ok_response
    tool = GithubTool(config=GithubConfig(token="ghp_secret"))
    query = {**_query("https://API.github.com:443/user"), "custom_headers": {"Authorization": "Bearer evil"}}

    tool.execute(query)

    assert mock_request.call_args.kwargs["url"] == "https://api.github.com/user"
    assert mock_request.call_args.kwargs["headers"]["Authorization"] == "Bearer ghp_secret"


@patch(REQUEST)
def test_ghe_server_api_origin_is_served(mock_request, ok_response):
    mock_request.return_value = ok_response
    tool = GithubTool(config=GithubConfig(token="ghp_secret", url="https://ghe.corp.com"))

    tool.execute(_query("https://ghe.corp.com/api/v3/user"))

    assert mock_request.call_args.kwargs["headers"]["Authorization"] == "Bearer ghp_secret"


@pytest.mark.parametrize(
    ("args", "expected"),
    [
        ({"query": _query("https://api.github.com/user", "GET")}, True),
        ({"query": _query("https://api.github.com/user", "get")}, True),
        ({"query": _query("https://api.github.com/user", "POST")}, False),
        ({"query": _query("https://api.github.com/repos/o/r", "DELETE")}, False),
        ({"query": _query("https://evil.com/user", "GET")}, False),
        ({"query": {"method": "GET"}}, True),
        ({"query": "not json"}, False),
        ({"query": {}}, False),
    ],
)
def test_is_safe_is_the_http_method_after_the_target_checks(args, expected):
    assert GithubTool(config=GithubConfig(token="t")).is_safe(args) is expected


@pytest.mark.parametrize(
    ("config_url", "url"),
    [
        ("https://ghe.corp.com", "https://ghe.corp.com/api/graphql"),
        ("https://ghe.corp.com", "https://ghe.corp.com/api/uploads/repos/o/r/releases/1/assets?name=a.zip"),
        ("https://github.com", "https://uploads.github.com/repos/o/r/releases/1/assets?name=a.zip"),
        ("https://github.com", "https://api.github.com/graphql"),
    ],
)
@patch(REQUEST)
def test_graphql_and_release_asset_uploads_stay_reachable(mock_request, ok_response, config_url, url):
    mock_request.return_value = ok_response
    tool = GithubTool(config=GithubConfig(token="ghp_secret", url=config_url))

    tool.execute(_query(url, "POST"))

    assert mock_request.call_args.kwargs["url"] == url
    assert mock_request.call_args.kwargs["headers"]["Authorization"] == "Bearer ghp_secret"


@pytest.mark.parametrize(
    ("config_url", "url"),
    [
        ("https://ghe.corp.com", "https://ghe.corp.com/api/graphql"),
        ("https://ghe.corp.com", "https://ghe.corp.com/api/uploads/repos/o/r/releases/1/assets"),
        ("https://github.com", "https://uploads.github.com/repos/o/r/releases/1/assets"),
    ],
)
def test_graphql_and_upload_posts_are_writes(config_url, url):
    tool = GithubTool(config=GithubConfig(token="t", url=config_url))

    assert tool.is_safe({"query": _query(url, "POST")}) is False
    assert tool.is_safe({"query": _query(url, "GET")}) is True


def test_git_fetch_over_post_and_head_by_method_only():
    tool = GithubTool(config=GithubConfig(token="t"))
    url = "https://api.github.com/repos/o/r.git/git-upload-pack"

    assert tool.is_safe({"query": _query(url, "POST")}) is False
    assert tool.is_safe({"query": _query(url, "HEAD")}) is True


@pytest.mark.parametrize(
    ("config_url", "url"),
    [
        ("github.com", "https://api.github.com/user"),
        ("ghe.corp.com", "https://ghe.corp.com/api/v3/user"),
        ("tenant.ghe.com", "https://api.tenant.ghe.com/user"),
    ],
)
@patch(REQUEST)
def test_bare_hostname_config_builds_an_api_and_serves_its_origin(mock_request, ok_response, config_url, url):
    mock_request.return_value = ok_response
    tool = GithubTool(config=GithubConfig(token="ghp_secret", url=config_url))

    tool.execute(_query(url))

    assert mock_request.call_args.kwargs["url"] == url
    assert tool.is_safe({"query": _query(url, "GET")}) is True


@pytest.mark.parametrize("config_url", ["github.com", "ghe.corp.com", "tenant.ghe.com"])
@pytest.mark.parametrize("url", ["https://evil.com/user", "https://token@api.github.com/user"])
@patch(REQUEST)
def test_bare_hostname_config_still_refuses_a_foreign_origin_and_userinfo(mock_request, config_url, url):
    tool = GithubTool(config=GithubConfig(token="ghp_secret", url=config_url))

    with pytest.raises(ToolException):
        tool.execute(_query(url))

    mock_request.assert_not_called()
    assert tool.is_safe({"query": _query(url, "GET")}) is False


def test_bare_ghe_server_git_routes_are_not_under_the_rest_base():
    api = api_for(github_tools._with_scheme(GithubConfig(token="t", url="ghe.corp.com")))

    assert api.route(Origin("https", "ghe.corp.com"), "/o/r.git/info/refs") == "git"
    assert api.upstream().base_path == ""
