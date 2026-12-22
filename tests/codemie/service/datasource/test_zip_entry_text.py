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


"""Tests for escape_for_display."""

import pytest

from codemie.service.datasource.zip_entry_text import escape_for_display


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("a\nb", "a\\x0ab"),
        ("a\rb", "a\\x0db"),
        ("a\tb", "a\\x09b"),
        ("a\x1bb", "a\\x1bb"),
        ("a\x00b", "a\\x00b"),
        ("a\x7fb", "a\\x7fb"),
        ("a\x85b", "a\\x85b"),
        ("a\u2028b", "a\\u2028b"),
        ("a\u2029b", "a\\u2029b"),
        ("a\u202eb", "a\\u202eb"),
        ("a\u061cb", "a\\u061cb"),
        ("a\u200eb", "a\\u200eb"),
        ("a\u2066b", "a\\u2066b"),
        ("a\u2069b", "a\\u2069b"),
        ("subdir\\clip.mp4", "subdir\\\\clip.mp4"),
        ("\\x0a", "\\\\x0a"),
    ],
)
def test_escapes_controls_and_backslash(raw, expected):
    assert escape_for_display(raw) == expected


@pytest.mark.parametrize("text", ["café.pdf", "文档/说明.txt", "a\u200db", "a\ufeffb", "plain/path.txt", ""])
def test_leaves_other_characters_intact(text):
    assert escape_for_display(text) == text


def test_long_name_keeps_length():
    assert len(escape_for_display("a" * 100000)) == 100000


def test_output_has_no_raw_control_character():
    out = escape_for_display("".join(chr(c) for c in range(0x20)) + "\x7f\x80\x9f\u2028\u202e")
    assert all(ord(ch) >= 0x20 and ord(ch) != 0x7F and not 0x80 <= ord(ch) <= 0x9F for ch in out)
