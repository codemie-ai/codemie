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

import logging
from unittest.mock import MagicMock, patch

import requests

from codemie_tools.git.bitbucket.custom_bitbucket_wrapper import CustomBitbucketApiWrapper, Sources
from codemie_tools.git.toolkit import GitToolkit

TOKEN = "s3cr3t-token"


def test_healthcheck_shows_typed_401():
    response = MagicMock()
    response.status_code = 401
    with patch(
        "codemie_tools.git.utils.CustomBitbucketApiWrapper",
        side_effect=requests.HTTPError("x", response=response),
    ):
        ok, message = GitToolkit.git_integration_healthcheck(
            {
                "repo_type": "bitbucket",
                "repo_link": "https://bitbucket.org/ws/repo.git",
                "base_branch": "main",
                "token": TOKEN,
            }
        )
    assert not ok
    assert "HTTP 401" in message and "api.bitbucket.org" in message and TOKEN not in message


def test_no_secrets_in_debug_logs(caplog):
    # the codemie_tools logger does not propagate to root, so attach the capture handler to it directly
    pkg_logger = logging.getLogger("codemie_tools")
    pkg_logger.addHandler(caplog.handler)
    caplog.set_level(logging.DEBUG)
    caplog.set_level(logging.DEBUG, logger="codemie_tools")
    try:
        _exercise()
    finally:
        pkg_logger.removeHandler(caplog.handler)
    assert caplog.records
    assert TOKEN not in caplog.text and "Authorization" not in caplog.text


def _exercise():
    session = MagicMock()
    session.request.return_value = MagicMock(status_code=200, reason="OK", text=f"body {TOKEN}")
    session.headers = {"Authorization": f"Bearer {TOKEN}"}
    sources = Sources("https://api.bitbucket.org/2.0/repositories/ws/repo/src")
    sources._session = session
    sources.request(method="POST", path="/x", data={"a": "b"}, headers={"Authorization": f"Bearer {TOKEN}"})
    with patch("codemie_tools.git.bitbucket.custom_bitbucket_wrapper.Cloud") as cloud_cls:
        cloud_cls.return_value._new_session_args = {}
        cloud_cls.return_value.repositories.get.return_value.data = {
            "type": "repository",
            "links": {"self": {"href": "https://api.bitbucket.org/2.0/repositories/ws/repo"}},
        }
        CustomBitbucketApiWrapper("https://api.bitbucket.org", TOKEN, "ws", "repo", "main", "main")
