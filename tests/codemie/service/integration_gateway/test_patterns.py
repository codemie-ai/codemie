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

from __future__ import annotations

from itertools import product

import pytest

from codemie.service.integration_gateway.patterns import contains, match


@pytest.mark.parametrize(
    ("a", "b", "expected"),
    [
        ("api/v4/**", "api/v4/projects/**", True),
        ("api/v4/**", "**/info/refs", False),
        ("**", "anything/at/all", True),
        ("**", "*", True),
        ("**", "a/*/b/**", True),
        ("*", "**", False),
        ("*", "abc", True),
        ("*", "a/b", False),
        ("a/*", "a/b", True),
        ("a/b", "a/*", False),
        ("a/*", "a/**", False),
        ("a/**", "a/*", True),
        ("*.git", "repo.git", True),
        ("*.git", "*.git", True),
        ("*.git", "*", False),
        ("*", "*.git", True),
        ("*/info/refs", "repo.git/info/refs", True),
        ("**/info/refs", "*/info/refs", True),
        ("*/info/refs", "**/info/refs", False),
        ("a/*/c", "a/**/c", False),
        ("a/**/c", "a/*/c", True),
        ("", "", True),
        ("", "*", False),
        ("*", "", True),
        ("**", "", True),
        ("a**", "a/b*", True),
        ("a*", "a/b", False),
        ("api/v4/projects/**", "api/v4/**", False),
    ],
)
def test_contains_pairs(a: str, b: str, expected: bool) -> None:
    assert contains(a, b) is expected


def test_contains_double_star_after_slash_does_not_match_the_bare_prefix() -> None:
    # `**` matches any characters, so "a/**" needs the "/" and never matches "a" itself.
    assert match("a/**", "a") is False
    assert contains("a/**", "a") is False
    assert contains("a/**", "a/") is True
    assert contains("a**", "a") is True


@pytest.mark.parametrize("pattern", ["", "*", "**", "a/*", "a/**", "*.git", "**/info/refs", "a/*/b**", "***"])
def test_contains_is_reflexive(pattern: str) -> None:
    assert contains(pattern, pattern) is True


_ALPHABET = ("a", "b", "x", "/")
_PATHS = ["".join(chars) for length in range(7) for chars in product(_ALPHABET, repeat=length)]
_PATTERNS = [
    "*",
    "**",
    "a",
    "a/*",
    "a/**",
    "a*",
    "a**",
    "*/b",
    "**/b",
    "a/*/b",
    "a/**/b",
    "*b",
    "**b",
    "a*b",
    "*/*",
    "a/b",
]


@pytest.mark.parametrize("a", _PATTERNS)
def test_contains_agrees_with_enumeration(a: str) -> None:
    """Over chars {a, b, x, /} ("x" stands for any other character) and paths up to six characters long."""
    matched_a = {path for path in _PATHS if match(a, path)}
    for b in _PATTERNS:
        enumerated = all(path in matched_a for path in _PATHS if match(b, path))
        assert contains(a, b) is enumerated, (a, b)
