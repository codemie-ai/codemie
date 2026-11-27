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

from codemie_tools.git.bitbucket.custom_bitbucket_wrapper import CustomBitbucketApiWrapper


def make_wrapper(token):
    cloud = MagicMock()
    cloud._new_session_args = {}
    cloud.repositories.get.return_value.data = {
        "type": "repository",
        "links": {"self": {"href": "https://api.bitbucket.org/2.0/repositories/ws/repo"}},
    }
    with patch("codemie_tools.git.bitbucket.custom_bitbucket_wrapper.Cloud", return_value=cloud) as cloud_cls:
        CustomBitbucketApiWrapper("https://api.bitbucket.org", token, "ws", "repo", "main", "main")
    return cloud_cls


@pytest.mark.parametrize(
    "token,expected",
    [
        ("user:app_pw", {"username": "user", "password": "app_pw"}),
        ("plain-access-token", {"token": "plain-access-token"}),
    ],
)
def test_auth_style_and_timeout(token, expected):
    cloud_cls = make_wrapper(token)
    cloud_cls.assert_called_once_with(url="https://api.bitbucket.org", timeout=15, **expected)
