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

"""GitlabTool is an adapter of the integration core: origin, safety and credential come from the Api."""

from unittest.mock import patch

import pytest

from codemie.core.exceptions import GitLabAuthRequiredException
from codemie_tools.core.vcs.gitlab.models import GitlabConfig
from codemie_tools.core.vcs.gitlab.tools import GitlabTool

MANAGER = "codemie.service.gitlab_oauth.token_manager.GitLabOAuthTokenManager"


def _query(url: str, method: str = "GET") -> dict:
    return {"method": method, "url": url, "method_arguments": {}}


@pytest.mark.parametrize(
    "url",
    [
        "https://user:pass@gitlab.example.com/api/v4/projects",
        "https://gitlab.example.com@evil.com/api/v4/projects",
        "https://evil.com@gitlab.example.com/api/v4/projects",
    ],
)
@patch("requests.request")
def test_userinfo_in_request_url_is_refused(mock_request, gitlab_tool, url):
    result = gitlab_tool.execute(_query(url))

    mock_request.assert_not_called()
    assert "userinfo" in str(result)


@pytest.mark.parametrize(
    "url", ["https://gitlab.example.com:443/api/v4/projects", "HTTPS://GitLab.Example.com/api/v4/projects"]
)
@patch("requests.request")
def test_explicit_default_port_equals_no_port(mock_request, gitlab_tool, mock_response, url):
    mock_request.return_value = mock_response

    gitlab_tool.execute(_query(url))

    assert mock_request.call_args.kwargs["url"] == "https://gitlab.example.com/api/v4/projects"
    assert mock_request.call_args.kwargs["headers"]["Authorization"] == "Bearer test_token"


@patch("requests.request")
def test_custom_authorization_header_cannot_override_plan(mock_request, gitlab_tool, mock_response):
    mock_request.return_value = mock_response
    query = {**_query("/api/v4/user"), "custom_headers": {"authorization": "Bearer evil", "X-Test": "1"}}

    gitlab_tool.execute(query)

    headers = mock_request.call_args.kwargs["headers"]
    assert headers["Authorization"] == "Bearer test_token"
    assert headers["X-Test"] == "1"
    assert "authorization" not in headers


@pytest.mark.parametrize(
    ("args", "expected"),
    [
        ({"query": _query("/api/v4/user", "GET")}, True),
        ({"query": _query("/api/v4/user", "get")}, True),
        ({"query": _query("/api/v4/user", "POST")}, False),
        ({"query": _query("/api/v4/user", "DELETE")}, False),
        ({"query": '{"method": "GET", "url": "/api/v4/user"}'}, True),
        ({"query": "not json"}, False),
        ({"query": {}}, False),
        ({"query": _query("https://evil.com/api/v4/user", "GET")}, False),
    ],
)
def test_is_safe_is_the_http_method_after_the_target_checks(gitlab_tool, args, expected):
    assert gitlab_tool.is_safe(args) is expected


def test_git_fetch_over_post_is_not_safe(gitlab_tool):
    url = "https://gitlab.example.com/g/p.git/git-upload-pack"

    assert gitlab_tool.is_safe({"query": _query(url, "POST")}) is False
    assert gitlab_tool.is_safe({"query": _query(url, "HEAD")}) is True


@patch("requests.request")
def test_oauth_token_comes_from_the_manager_through_the_plan(mock_request, mock_response):
    mock_request.return_value = mock_response
    cfg = GitlabConfig(url="https://gitlab.com", auth_type="oauth", integration_id="s1", acting_user_id="u1")
    with patch(MANAGER) as manager:
        manager.return_value.get_valid_access_token.return_value = "tok"
        GitlabTool(config=cfg).execute(_query("/api/v4/user"))

    manager.return_value.get_valid_access_token.assert_called_once_with("s1", "u1")
    assert mock_request.call_args.kwargs["headers"]["Authorization"] == "Bearer tok"


@patch("requests.request")
def test_oauth_consent_required_surfaces_the_connect_gate(mock_request):
    cfg = GitlabConfig(url="https://gitlab.com", auth_type="oauth", integration_id="s1", acting_user_id="u1")
    with patch(MANAGER) as manager:
        manager.return_value.get_valid_access_token.side_effect = GitLabAuthRequiredException("s1")
        with pytest.raises(GitLabAuthRequiredException):
            GitlabTool(config=cfg).execute(_query("/api/v4/user"))

    mock_request.assert_not_called()
