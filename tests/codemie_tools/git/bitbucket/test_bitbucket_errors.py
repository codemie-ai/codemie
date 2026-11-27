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
import requests

from codemie_tools.base.errors import InvalidCredentialsError
from codemie_tools.base.utils import humanize_error
from codemie_tools.git.bitbucket.bitbucket_errors import BitbucketApiError, BitbucketUnsupportedHostError
from codemie_tools.git.utils import GitCredentials, init_bitbucket_api_wrapper, validate_bitbucket

TOKEN = "s3cr3t-token"


def http_error(status):
    response = MagicMock()
    response.status_code = status
    return requests.HTTPError("boom " + TOKEN, response=response)


@pytest.fixture
def creds():
    return GitCredentials(repo_link="https://bitbucket.org/ws/repo.git", base_branch="main", token=TOKEN)


@pytest.mark.parametrize(
    "exc,expected",
    [
        (http_error(401), "HTTP 401"),
        (http_error(403), "HTTP 403"),
        (http_error(404), "HTTP 404"),
        (http_error(429), "HTTP 429"),
        (http_error(500), "HTTP 500"),
        (requests.Timeout("t " + TOKEN), "timeout"),
        (requests.ConnectionError("c " + TOKEN), "connection"),
    ],
)
def test_validate_raises_typed_error(creds, exc, expected):
    with patch("codemie_tools.git.utils.CustomBitbucketApiWrapper", side_effect=exc):
        with pytest.raises(BitbucketApiError) as ei:
            validate_bitbucket(None, creds)
        assert init_bitbucket_api_wrapper(creds) is None
    message = str(ei.value)
    assert expected in message and "api.bitbucket.org" in message
    assert TOKEN not in message
    assert humanize_error(ei.value) == message


def test_401_does_not_blame_scope_only(creds):
    with patch("codemie_tools.git.utils.CustomBitbucketApiWrapper", side_effect=http_error(401)):
        with pytest.raises(BitbucketApiError, match="only one possible cause"):
            validate_bitbucket(None, creds)


def test_unsupported_host_passes_through():
    bad = GitCredentials(repo_link="https://host.example/scm/P/r.git", base_branch="main", token=TOKEN)
    with pytest.raises(BitbucketUnsupportedHostError, match="host host.example"):
        validate_bitbucket(None, bad)
    assert init_bitbucket_api_wrapper(bad) is None


def test_other_exception_keeps_generic_text(creds):
    with patch("codemie_tools.git.utils.CustomBitbucketApiWrapper", side_effect=KeyError("x")):
        with pytest.raises(InvalidCredentialsError, match="check your Git credentials"):
            validate_bitbucket(None, creds)
