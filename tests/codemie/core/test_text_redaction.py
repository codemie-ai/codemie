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

"""Unit tests for the shared redaction rule set in codemie.core.text_redaction."""

from __future__ import annotations

import time

import pytest

from codemie.core.text_redaction import has_token, has_userinfo, redact_text, redact_url, redact_values

_SIZE = 2**20
_LIMIT_SECONDS = 2.0
# Synthetic secrets are split so secret scanners do not read them as real ones.
_SK = "sk-" + "proj-abcdefghijklmnop"
_GHP = "gh" + "p_abcDEF123"
_GITHUB_PAT = "github" + "_pat_11AB_cd-ef"
_GLPAT = "glpat" + "-AbC_12-x"
_GLPAT_DOTTED = "glpat" + "-abc.01.def"


class TestRedactUrl:
    @pytest.mark.parametrize(
        ("url", "expected"),
        [
            pytest.param("https://u:p@h/x?a=1&b=2", "https://h/x?a=***&b=***", id="userinfo-and-query"),
            pytest.param("https://h/x?flag", "https://h/x?***", id="bare-segment"),
            pytest.param("https://h/x?a=1&flag", "https://h/x?a=***&***", id="mixed-segments"),
            pytest.param("https://u:p@h/r.git", "https://h/r.git", id="userinfo-path"),
            pytest.param("https://u:p@h", "https://h", id="userinfo-no-path"),
            pytest.param("https://u:p@ss@h/x", "https://h/x", id="at-in-password"),
            pytest.param("https://u:pa'ss@h/x", "https://h/x", id="quote-in-password"),
            pytest.param("https://h/x", "https://h/x", id="no-userinfo"),
            pytest.param("https://h/x?a='&b=S", "https://h/x?a=***&b=***", id="single-quote-in-query"),
            pytest.param('https://h/x?a="&b=S', "https://h/x?a=***&b=***", id="double-quote-in-query"),
            pytest.param("/api/v4/projects?private_token=abc", "/api/v4/projects?private_token=***", id="relative"),
            pytest.param("https://h/repos/org/sk-learn/pulls", "https://h/repos/org/sk-learn/pulls", id="sk-path"),
            pytest.param("https://h/x/refs/heads/sk-123", "https://h/x/refs/heads/sk-123", id="sk-ref"),
            pytest.param("https://h/" + _SK + "/x", "https://h/" + _SK + "/x", id="token-shape-in-path-kept"),
            pytest.param("https://h/x@y/z", "https://h/x@y/z", id="at-in-path-kept"),
            pytest.param("//u:p@h/x?a=1", "//h/x?a=***", id="scheme-relative-userinfo"),
        ],
    )
    def test_redacts_userinfo_and_query_values(self, url, expected):
        assert redact_url(url) == expected

    def test_kept_query_names_keep_their_value(self):
        url = "https://h/x?service=git-upload-pack&a=1"

        assert redact_url(url, kept_query=frozenset({"service"})) == "https://h/x?service=git-upload-pack&a=***"

    def test_token_rule_runs_on_kept_query_values(self):
        url = "https://h/x?t=" + _GHP

        assert redact_url(url, kept_query=frozenset({"t"})) == "https://h/x?t=***"


class TestRedactText:
    @pytest.mark.parametrize(
        ("text", "expected"),
        [
            pytest.param("https://u:p@h/x?a=1&b=2", "https://h/x?a=***&b=***", id="url-userinfo-and-query"),
            pytest.param("see https://h/x?flag now", "see https://h/x?*** now", id="url-bare-segment"),
            pytest.param("git clone 'https://u:p@h/r.git'", "git clone 'https://h/r.git'", id="shell-quoted"),
            pytest.param("https://u:p@h", "https://h", id="url-no-path"),
            pytest.param("https://u:p@ss@host/x", "https://host/x", id="url-at-in-password"),
            pytest.param("https://u:" + "p" * 300 + "@host/x", "https://host/x", id="url-long-password"),
            pytest.param("ssh://git@host/r", "ssh://host/r", id="url-user-only"),
            pytest.param("Authorization: Bearer abc", "Authorization: Bearer ***", id="bearer"),
            pytest.param("Authorization: Bearer abc.def", "Authorization: Bearer ***", id="bearer-dotted"),
            pytest.param("bearer 'abc'", "bearer '***'", id="bearer-single-quoted"),
            pytest.param('Bearer "abc"', 'Bearer "***"', id="bearer-double-quoted"),
            pytest.param("BEARER abc", "BEARER ***", id="bearer-uppercase"),
            pytest.param("use Bearer abc.", "use Bearer ***.", id="bearer-sentence-final-dot"),
            pytest.param("token " + _GLPAT + " end", "token *** end", id="gitlab-pat"),
            pytest.param("glpat" + "-abc", "***", id="gitlab-pat-short"),
            pytest.param(_GLPAT_DOTTED, "***", id="gitlab-pat-dotted"),
            pytest.param("use " + _GLPAT_DOTTED + ".", "use ***.", id="gitlab-pat-sentence-final-dot"),
            pytest.param(_GHP, "***", id="github-classic"),
            pytest.param("x=" + _GITHUB_PAT, "x=***", id="github-fine-grained"),
            pytest.param("key: " + _SK, "key: ***", id="openai-key"),
            pytest.param("key: " + _SK + ".", "key: ***.", id="openai-key-sentence-final-dot"),
            pytest.param("https://h/" + _SK, "https://h/***", id="token-over-whole-text"),
        ],
    )
    def test_redacts_urls_and_token_shapes(self, text, expected):
        assert redact_text(text) == expected

    @pytest.mark.parametrize(
        "text",
        [
            "",
            "ls -la /tmp",
            "mail user@example.com about it",
            "https://host/path",
            "Привет, мир",
            "task-runner and desk-top",
            "sk-learn",
            "pip install sk-learn",
            "sk-" + "a" * 15,
        ],
    )
    def test_text_without_secrets_is_unchanged(self, text):
        assert redact_text(text) == text

    def test_query_values_are_masked(self):
        assert redact_text("https://host/path?q=1") == "https://host/path?q=***"

    def test_kept_query_names_keep_their_value(self):
        text = "https://h/x?service=git-upload-pack&a=1"

        assert redact_text(text, kept_query=frozenset({"service"})) == "https://h/x?service=git-upload-pack&a=***"


class TestRedactTextCutRun:
    """The runtime cuts a ``$`` line at 1 KB and appends "…"; a ``://`` run cut inside its authority is masked."""

    @pytest.mark.parametrize(
        ("text", "expected"),
        [
            pytest.param("$ git clone https://u:" + "tok…", "$ git clone https://***…", id="cut-in-password"),
            pytest.param("https://u…", "https://***…", id="cut-in-user"),
            pytest.param(
                "$ git clone https://u:" + "tok… more https://a:" + "b@h/x?q=1",
                "$ git clone https://***… more https://h/x?q=***",
                id="cut-run-then-full-url",
            ),
        ],
    )
    def test_cut_authority_run_is_masked(self, text, expected):
        assert redact_text(text) == expected

    @pytest.mark.parametrize("text", ["https://h/x…", "https://h?a…", "https://h#f…"])
    def test_cut_after_authority_keeps_todays_result(self, text):
        assert redact_text(text) == redact_url(text)

    @pytest.mark.parametrize("text", ["$ git clone https://u:" + "tok…", "https://u… more https://a:" + "b@h/x?q=1"])
    def test_cut_rule_is_idempotent(self, text):
        once = redact_text(text)

        assert redact_text(once) == once


class TestHasUserinfo:
    @pytest.mark.parametrize(
        "text",
        [
            "'https://u:p@h/r.git'",
            "https://u:p@h",
            "https://u:p@ss@h/x",
            "https://u:pa'ss@h/x",
            "git clone ssh://git@host/r",
        ],
    )
    def test_true_for_urls_with_userinfo(self, text):
        assert has_userinfo(text) is True

    @pytest.mark.parametrize(
        "text",
        [
            "https://h/x",
            "https://h/x@y",
            "https://h/x?a=b@c",
            "mail user@example.com",
            "u:p@h/x",
            "https://h mail a@b",
            "",
        ],
    )
    def test_false_without_userinfo(self, text):
        assert has_userinfo(text) is False


class TestHasToken:
    @pytest.mark.parametrize(
        "text",
        ["Bearer abc", "bearer 'abc'", "glpat" + "-abc", _GLPAT_DOTTED, _GHP, "x=" + _GITHUB_PAT, "key " + _SK],
    )
    def test_true_for_token_shapes(self, text):
        assert has_token(text) is True

    @pytest.mark.parametrize(
        "text",
        ["", "sk-learn", "sk-" + "a" * 15, "task-runner", "https://u:p@h/x", "plain text"],
    )
    def test_false_without_token_shapes(self, text):
        assert has_token(text) is False


class TestNeverRaises:
    @pytest.mark.parametrize("text", ["http://[::1", "http://[", "://@", "?", "%"])
    @pytest.mark.parametrize("func", [redact_text, redact_url, has_userinfo, has_token, redact_values])
    def test_returns_without_raising(self, func, text):
        func(text)


class TestLinearTime:
    @staticmethod
    def _elapsed(func, text):
        start = time.perf_counter()
        func(text)
        return time.perf_counter() - start

    @pytest.mark.parametrize(
        "text",
        [
            pytest.param("ab:/" * (_SIZE // 4), id="scheme-chars-without-separator"),
            pytest.param("https://h/x?" + "&a" * (_SIZE // 2), id="query-segments"),
            pytest.param("://" + "a" * _SIZE, id="long-userinfo-without-at"),
            pytest.param("sk-" * (_SIZE // 3), id="repeated-sk-prefix"),
            pytest.param("sk-" + "a" * 15 + " " * (_SIZE // 19), id="short-sk"),
            pytest.param("glpat" + "-a." * (_SIZE // 9), id="repeated-glpat-dots"),
            pytest.param("ghp_ " * (_SIZE // 5), id="repeated-ghp-prefix"),
            pytest.param("bearer" * (_SIZE // 6), id="repeated-bearer"),
            pytest.param("bearer " * (_SIZE // 7), id="repeated-bearer-words"),
        ],
    )
    @pytest.mark.parametrize("func", [redact_text, redact_url, has_userinfo, has_token])
    def test_hostile_input_is_linear(self, func, text):
        baseline = self._elapsed(func, "lorem ipsum " * (_SIZE // 12))

        elapsed = self._elapsed(func, text)

        assert elapsed < _LIMIT_SECONDS
        assert elapsed < max(baseline * 50, 0.5)


class TestRedactValues:
    def test_redacts_strings_nested_in_dicts_and_lists(self):
        value = {"cmd": "git clone https://u:p@h/x?a=1", "args": [_GHP, 3, None], "opt": {"h": "Bearer t"}}

        assert redact_values(value) == {
            "cmd": "git clone https://h/x?a=***",
            "args": ["***", 3, None],
            "opt": {"h": "Bearer ***"},
        }

    def test_leaves_non_strings_untouched(self):
        value = {"n": 1, "f": 1.5, "b": True, "none": None, "nested": [[2, {"k": False}]]}

        assert redact_values(value) == value
