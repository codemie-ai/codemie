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

"""A failed setup's result made safe for the backend log (slice 4h, AC11)."""

from __future__ import annotations

import pytest

from codemie.service.codeminions.sessions.setup_result import bounded_setup_result


def test_none_is_empty():
    assert bounded_setup_result(None) == ""


def test_plain_userinfo_is_removed():
    assert bounded_setup_result("clone https://u:tok@h/r failed") == "clone https://h/r failed"


def test_a_raw_at_in_the_password_leaves_nothing_of_it():
    logged = bounded_setup_result("clone https://u:p@ss@h/r failed")
    assert logged == "clone https://h/r failed"


def test_userinfo_of_each_url_is_removed():
    logged = bounded_setup_result("a https://u:x@h/r b http://v:y@g/s")
    assert logged == "a https://h/r b http://g/s"


@pytest.mark.parametrize("control", ["\n", "\r", "\t", "\x1b", "\x00", "\x7f"])
def test_control_characters_become_spaces(control):
    assert bounded_setup_result(f"failed{control}FORGED line") == "failed FORGED line"


def test_a_result_with_a_newline_logs_as_one_line():
    logged = bounded_setup_result("failed: timeout\n2026-11-20 ERROR forged entry\r\n")
    assert "\n" not in logged and "\r" not in logged


def test_the_result_is_cut_to_200_characters_after_redaction():
    logged = bounded_setup_result("https://u:tok@h/r " + "x" * 300)
    assert logged == ("https://h/r " + "x" * 300)[:200]


def test_query_values_are_masked():
    logged = bounded_setup_result("git clone https://u:p@h/r.git?x=1 failed")
    assert logged == "git clone https://h/r.git?x=*** failed"
    assert "u:p" not in logged


def test_a_token_is_masked():
    logged = bounded_setup_result("auth " + "glpat-" + "abcdefghij" + " rejected")
    assert logged == "auth *** rejected"
