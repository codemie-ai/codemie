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

"""iac_export credential detection delegates userinfo and token shapes to the shared core helpers."""

import pytest

from codemie.service.iac_export.redaction import (
    has_literal_credential,
    text_has_credentials,
    url_has_credentials,
)

_GLPAT = "glpat-" + "abcdefghij0123456789"
_GITHUB_PAT = "github_" + "pat_" + "11ABCDEFG0123456789"

_USERINFO_URLS = [
    "https://u:pa'ss@h/x",
    "https://u:p@h/r.git",
    "https://u:p@h",
    "https://u:p@ss@h/x",
]


@pytest.mark.parametrize("literal", [_GLPAT, _GITHUB_PAT])
def test_text_has_credentials_detects_shared_token_shapes(literal):
    assert text_has_credentials(f"run {literal}") is True


@pytest.mark.parametrize("literal", [_GLPAT, _GITHUB_PAT])
def test_has_literal_credential_detects_shared_token_shapes(literal):
    assert has_literal_credential(f"use {literal} here") is True


@pytest.mark.parametrize("url", _USERINFO_URLS)
def test_userinfo_urls_are_credentials_everywhere(url):
    assert url_has_credentials(url) is True
    assert text_has_credentials(url) is True
    assert has_literal_credential(url) is True


def test_url_without_userinfo_is_clean():
    url = "https://example.com/repo/path"
    assert url_has_credentials(url) is False
    assert text_has_credentials(url) is False
    assert has_literal_credential(url) is False


@pytest.mark.parametrize("prose", ["Authenticate with a Bearer token", "glpat-xxxx"])
def test_has_literal_credential_ignores_bearer_prose_and_placeholders(prose):
    assert has_literal_credential(prose) is False
