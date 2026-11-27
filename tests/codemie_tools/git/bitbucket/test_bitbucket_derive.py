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

import pytest

from codemie_tools.git.bitbucket.bitbucket_errors import (
    BitbucketUnsupportedHostError,
    derive_bitbucket_cloud_target,
)


def test_cloud_link():
    assert derive_bitbucket_cloud_target("https://bitbucket.org/ws/repo.git") == (
        "https://api.bitbucket.org",
        "ws",
        "repo",
    )


@pytest.mark.parametrize(
    "link,host",
    [
        ("https://host.example/scm/PROJ/repo.git", "host.example"),
        ("https://bitbucket.org.evil.example/a/b", "bitbucket.org.evil.example"),
        ("https://evil.example/bitbucket.org/a", "evil.example"),
        ("http://bitbucket.org/a/b", "bitbucket.org"),
    ],
)
def test_unsupported_host(link, host):
    with pytest.raises(BitbucketUnsupportedHostError, match=f"not supported; host {host}"):
        derive_bitbucket_cloud_target(link)
