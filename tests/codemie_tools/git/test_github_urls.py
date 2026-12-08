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

from codemie_tools.git.github.custom_github_api_wrapper import _normalize_github_base_url
from codemie_tools.git.github.urls import github_api_base_url


@pytest.mark.parametrize(
    "value, expected",
    [
        ("https://github.com/acme", "https://api.github.com"),
        ("github.com", "https://api.github.com"),
        ("https://ghe.corp:8443/x", "https://ghe.corp:8443/api/v3"),
        ("ghe.corp", "https://ghe.corp/api/v3"),
        ("   ", None),
        (None, None),
    ],
)
def test_github_api_base_url_maps_hosts(value, expected):
    assert github_api_base_url(value) == expected


def test_wrapper_reuses_the_moved_rule():
    assert _normalize_github_base_url is github_api_base_url


def test_annotations_use_pep604_optional():
    """CR-004: the new module annotates with `X | None` under postponed evaluation, not typing.Optional."""
    assert github_api_base_url.__annotations__ == {"value": "str | None", "return": "str | None"}
