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

import httpx
import pytest

from codemie.service.provider.scheduler_token_provider import SchedulerTokenProvider

MODULE = "codemie.service.provider.scheduler_token_provider"


@pytest.fixture(autouse=True)
def clean_provider():
    SchedulerTokenProvider._token = None
    SchedulerTokenProvider._expires_at = 0.0
    with patch(f"{MODULE}.config") as mock_config:
        mock_config.PROVIDER_SCHEDULER_TOKEN_URL = "https://idp/token"
        mock_config.PROVIDER_SCHEDULER_CLIENT_ID = "client"
        mock_config.PROVIDER_SCHEDULER_CLIENT_SECRET = "secret"
        yield mock_config
    SchedulerTokenProvider._token = None
    SchedulerTokenProvider._expires_at = 0.0


def token_response(token="t1", expires_in=300):
    response = MagicMock()
    response.json.return_value = {"access_token": token, "expires_in": expires_in}
    return response


def test_is_configured_requires_all_settings(clean_provider):
    assert SchedulerTokenProvider.is_configured() is True
    clean_provider.PROVIDER_SCHEDULER_CLIENT_SECRET = ""
    assert SchedulerTokenProvider.is_configured() is False


@patch(f"{MODULE}.httpx.post")
def test_get_token_uses_client_credentials_and_caches(mock_post):
    mock_post.return_value = token_response()

    assert SchedulerTokenProvider.get_token() == "t1"
    assert SchedulerTokenProvider.get_token() == "t1"

    mock_post.assert_called_once()
    assert mock_post.call_args.kwargs["data"]["grant_type"] == "client_credentials"


@patch(f"{MODULE}.httpx.post")
def test_get_token_requests_new_one_near_expiry(mock_post):
    mock_post.side_effect = [token_response("t1", expires_in=10), token_response("t2")]

    assert SchedulerTokenProvider.get_token() == "t1"
    assert SchedulerTokenProvider.get_token() == "t2"


@patch(f"{MODULE}.httpx.post")
def test_get_token_error_does_not_expose_response_body(mock_post):
    response = MagicMock(status_code=401, text="client_secret=secret")
    mock_post.return_value.raise_for_status.side_effect = httpx.HTTPStatusError(
        "denied", request=MagicMock(), response=response
    )

    with pytest.raises(ValueError) as exc:
        SchedulerTokenProvider.get_token()

    assert "401" in str(exc.value)
    assert "secret" not in str(exc.value)


def json_response(body):
    response = MagicMock()
    response.json.return_value = body
    return response


@pytest.mark.parametrize(
    "body",
    [
        ["not", "an", "object"],
        "plain string",
        {},
        {"access_token": ""},
        {"access_token": None},
        {"access_token": 123},
    ],
)
@patch(f"{MODULE}.httpx.post")
def test_get_token_rejects_malformed_response_and_caches_nothing(mock_post, body):
    mock_post.return_value = json_response(body)

    with pytest.raises(ValueError):
        SchedulerTokenProvider.get_token()

    assert SchedulerTokenProvider._token is None


@pytest.mark.parametrize("expires_in", ["120", None, "soon", {"x": 1}])
@patch(f"{MODULE}.httpx.post")
def test_get_token_tolerates_malformed_expires_in(mock_post, expires_in):
    mock_post.return_value = json_response({"access_token": "t1", "expires_in": expires_in})

    assert SchedulerTokenProvider.get_token() == "t1"
    assert SchedulerTokenProvider._expires_at > 0


@patch(f"{MODULE}.httpx.post")
def test_get_token_rejects_non_json_body(mock_post):
    mock_post.return_value.json.side_effect = ValueError("Expecting value")

    with pytest.raises(ValueError):
        SchedulerTokenProvider.get_token()


@patch(f"{MODULE}.httpx.post", side_effect=httpx.ConnectError("down"))
def test_get_token_network_error_raises_value_error(_mock_post):
    with pytest.raises(ValueError):
        SchedulerTokenProvider.get_token()
