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

"""The shared git smart-HTTP rules: the credential username, the clone URL and header forms, and the operation."""

from __future__ import annotations

import base64

import pytest

from codemie.service.git_http import (
    DEFAULT_GIT_USERNAME,
    GITHUB_APP_GIT_USERNAME,
    basic_auth_extra_header,
    clone_url_with_credentials,
    git_username,
    smart_http_operation,
)

TOKEN = "tok-" + "value"


def test_pat_with_token_name_uses_it_as_username():
    assert git_username("deploy-bot") == "deploy-bot"


@pytest.mark.parametrize("token_name", [None, ""])
def test_pat_without_token_name_uses_oauth2(token_name):
    assert git_username(token_name) == "oauth2" == DEFAULT_GIT_USERNAME


def test_github_app_uses_x_access_token_whatever_the_token_name():
    assert git_username("deploy-bot", github_app=True) == "x-access-token" == GITHUB_APP_GIT_USERNAME


@pytest.mark.parametrize(
    ("link", "username", "token", "expected"),
    [
        ("https://gitlab.example.com/g/r.git", "oauth2", TOKEN, f"https://oauth2:{TOKEN}@gitlab.example.com/g/r.git"),
        ("https://old@gitlab.example.com/g/r.git", "bot", TOKEN, f"https://bot:{TOKEN}@gitlab.example.com/g/r.git"),
        ("https://h.example:8443/r.git", "a b/c", "x/y z@", "https://a%20b%2Fc:x/y%20z%40@h.example:8443/r.git"),
    ],
)
def test_clone_url_embeds_quoted_username_and_token(link, username, token, expected):
    assert clone_url_with_credentials(link, username, token) == expected


def test_extra_header_is_basic_with_an_empty_username():
    expected = "http.extraHeader=Authorization: Basic " + base64.b64encode(f":{TOKEN}".encode()).decode()
    assert basic_auth_extra_header(TOKEN) == expected


@pytest.mark.parametrize(
    ("method", "path", "expected"),
    [
        ("POST", "g/r.git/git-upload-pack", "read"),
        ("POST", "g/sub/r.git/git-receive-pack", "write"),
        ("GET", "g/r.git/info/refs", "read"),
        ("HEAD", "g/r.git/info/refs", "read"),
        ("POST", "g/r.git/info/refs", None),
        ("PUT", "g/r.git/git-upload-pack", None),
        ("POST", "g/r.git/git-upload-pack/", None),
        ("POST", "g/r.git/git-upload-pack%3F", None),
        ("post", "g/r.git/git-upload-pack", None),
        ("POST", "g/r.git/other", None),
    ],
)
def test_smart_http_operation(method, path, expected):
    assert smart_http_operation(method, path) == expected


def test_info_refs_for_a_push_advertisement_is_a_read():
    """`info/refs?service=git-receive-pack` only lists refs; the push itself is the receive-pack POST."""
    assert smart_http_operation("GET", "info/refs") == "read"
    assert smart_http_operation("GET", "g/r.git/xinfo/refs") is None
