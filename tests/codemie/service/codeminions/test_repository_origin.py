# Copyright 2026 EPAM Systems, Inc. ("EPAM")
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

"""``matching_repository``: the configured repository a gateway record's URL falls under."""

from __future__ import annotations

import pytest

from codemie.service.codeminions.repository_origin import matching_repository

_REPOS = [("app", "https://GitHub.com:443/org/app/"), ("lib", "https://github.com/org/lib"), ("bad", "not a url")]


@pytest.mark.parametrize(
    ("url", "name"),
    [
        ("https://github.com/org/app", "app"),
        ("https://GITHUB.com/org/app/info/refs?service=x", "app"),
        ("https://github.com/org/lib/git-upload-pack", "lib"),
        ("https://github.com/org/application", None),
        ("https://github.com/org/App", None),
        ("https://example.com/org/app", None),
        ("plain text", None),
    ],
)
def test_a_url_matches_the_one_configured_repository_it_falls_under(url, name):
    assert matching_repository(url, _REPOS) == name


def test_the_longest_configured_prefix_wins():
    repos = [("org", "https://github.com/org"), ("app", "https://github.com/org/app")]

    assert matching_repository("https://github.com/org/app/info/refs", repos) == "app"


def test_a_tie_matches_none():
    repos = [("one", "https://github.com/org/app"), ("two", "https://github.com:443/org/app/")]

    assert matching_repository("https://github.com/org/app", repos) is None
