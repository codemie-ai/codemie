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

"""Tests for the string/comment masker and its fail-closed contract."""

import ast
import sys
import time
import tokenize
import unittest
from unittest.mock import patch

from codemie_tools.data_management.code_executor import code_masker
from codemie_tools.data_management.code_executor.code_masker import (
    MAX_VALIDATED_CODE_CHARS,
    MaskedViews,
    compact_whitespace,
    mask_code,
)

BLANK = "\x01"
DATA = "subprocess.run"
REAL_CALL = 'os.system("ls")'
MASKER_LOGGER = "codemie_tools.data_management.code_executor.code_masker"


def _with_real_call(case: str) -> str:
    return f"{case}\n{REAL_CALL}"


class TestCompactWhitespace(unittest.TestCase):
    def test_each_run_becomes_one_character(self):
        view = compact_whitespace("a" + " " * 50 + "b\t\t c")

        self.assertEqual("a b c", view.text)

    def test_a_run_with_a_newline_keeps_a_newline(self):
        view = compact_whitespace("a  \n   b")

        self.assertEqual("a\nb", view.text)

    def test_single_whitespace_characters_are_untouched(self):
        text = "a b\nc\td"

        self.assertEqual(text, compact_whitespace(text).text)

    def test_empty_text(self):
        view = compact_whitespace("")

        self.assertEqual("", view.text)
        self.assertEqual(0, view.source_offset(0))

    def test_offsets_map_back_to_the_source(self):
        text = "ab" + " " * 10 + "cd" + "\n\n\n" + "ef"
        view = compact_whitespace(text)

        self.assertEqual("ab cd\nef", view.text)
        for offset, char in enumerate(view.text):
            if not char.isspace():
                self.assertEqual(char, text[view.source_offset(offset)])

    def test_a_run_maps_to_its_start_and_the_text_after_it_to_its_end(self):
        text = "a" + " " * 9 + "b"
        view = compact_whitespace(text)

        self.assertEqual(1, view.source_offset(1))
        self.assertEqual(10, view.source_offset(2))
        self.assertEqual(len(text), view.source_offset(len(view.text)))

    def test_a_long_run_is_linear(self):
        started = time.perf_counter()
        view = compact_whitespace("x = 1\n" + " " * 2_000_000 + "\n")

        self.assertLess(time.perf_counter() - started, 2)
        self.assertEqual("x = 1\n", view.text)


class TestMaskingKeepsCodeVisible(unittest.TestCase):
    """The data text is blanked while the real call that follows it stays visible."""

    CASES = {
        "form feed in string": f'x = "\x0c {DATA}"',
        "form feed in comment": f"# \x0c {DATA}",
        "nel in string": f'x = "\x85 {DATA}"',
        "nel in comment": f"# \x85 {DATA}",
        "u2028 in string": f'x = "  {DATA}"',
        "u2028 in comment": f"#   {DATA}",
        "u2029 in string": f'x = "  {DATA}"',
        "non ascii before string": f'é = "ünï"; y = "{DATA}"',
        "cjk before string": f'x = "日本語"; y = "{DATA}"',
        "astral before string": f's = "😀😀"; t = "{DATA}"',
        "astral in comment": f"# 😀 {DATA}",
        "tabs": f'if True:\n\tx = "\t{DATA}\t"',
        "single quoted line continuation": f"x = 'abc \\\n {DATA}'",
        "hash inside string": f'x = "#"; y = "{DATA}"',
        "only hash string": 'x = "#"',
        "comment with quotes": f"# it's a \"quoted {DATA}",
        "comment with triple quotes": f'# """ {DATA}',
        "raw bytes prefix": f'x = rb"{DATA}"',
        "raw prefix": f'x = r"{DATA}"',
        "unicode prefix": f'x = u"{DATA}"',
        "bytes prefix": f"x = b'{DATA}'",
        "upper case prefix": f'x = Rb"{DATA}"',
        "triple double quoted": f'x = """\n{DATA}\n"""',
        "triple single quoted": f"x = '''{DATA}'''",
        "docstring": f'def f():\n    """{DATA}"""',
        "fstring doubled braces": f'x = f"{{{{ {DATA} }}}} {{os.getcwd()}} }}}} tail"',
        "fstring doubled closing brace": f'x = f"}}}} {DATA}"',
        "fstring format spec": f'x = f"{{os.getcwd():>{DATA}}}"',
        "triple quoted fstring": f'x = f"""\n{DATA} {{os.getcwd()}}\n"""',
        "adjacent strings": f'x = "a" "{DATA}"',
        "escaped quote": f'x = "a\\" {DATA}"',
        "empty strings": f'x = ""; y = \'\'; z = "{DATA}"',
    }

    def test_data_is_blanked_and_real_call_stays_visible(self):
        for name, case in self.CASES.items():
            with self.subTest(case=name):
                code = _with_real_call(case)

                views = mask_code(code)

                self.assertTrue(views.masked, views.reason)
                self.assertIsNone(views.reason)
                self.assertEqual(len(code), len(views.regex_view))
                self.assertEqual(len(code), len(views.check_text))
                self.assertIn("os.system(", views.regex_view)
                self.assertNotIn(DATA, views.regex_view)
                self.assertNotIn(DATA, views.check_text)
                ast.parse(views.check_text)

    def test_fstring_expression_stays_code(self):
        code = _with_real_call(f'x = f"{{{{ {DATA} }}}} {{os.getcwd()}} tail"')

        views = mask_code(code)

        self.assertTrue(views.masked, views.reason)
        self.assertIn("{os.getcwd()}", views.regex_view)
        self.assertNotIn("tail", views.regex_view)

    def test_dangerous_fstring_expression_stays_visible(self):
        code = 'x = f"safe {subprocess.run(a)} text"'

        views = mask_code(code)

        self.assertTrue(views.masked, views.reason)
        self.assertIn("subprocess.run(a)", views.regex_view)

    def test_code_without_strings_or_comments_is_unchanged(self):
        code = "import os\nos.system(1)\n"

        views = mask_code(code)

        self.assertEqual(MaskedViews(code, code, True, None), views)

    def test_empty_code(self):
        views = mask_code("")

        self.assertTrue(views.masked)
        self.assertEqual("", views.regex_view)


class TestMaskedViewShape(unittest.TestCase):
    """Exact view text for small inputs: quotes and prefixes stay, filler is U+0001."""

    def test_simple_string_keeps_quotes(self):
        views = mask_code('x = "abc"\n')

        self.assertEqual(f'x = "{BLANK * 3}"\n', views.check_text)
        self.assertEqual(f'x = "{BLANK * 3}"\n', views.regex_view)

    def test_prefix_is_kept(self):
        views = mask_code("x = rb'ab'\n")

        self.assertEqual(f"x = rb'{BLANK * 2}'\n", views.regex_view)

    def test_comment_keeps_hash(self):
        views = mask_code("x = 1  # note\n")

        self.assertEqual(f"x = 1  #{BLANK * 5}\n", views.regex_view)

    def test_multiline_string_regex_view_blanks_newline_check_text_keeps_it(self):
        views = mask_code('x = """a\nb"""\n')

        self.assertEqual(f'x = """{BLANK}\n{BLANK}"""\n', views.check_text)
        self.assertEqual(f'x = """{BLANK * 3}"""\n', views.regex_view)

    def test_backslash_before_newline_is_kept_in_check_text(self):
        views = mask_code("x = 'ab\\\ncd'\n")

        self.assertEqual(f"x = '{BLANK * 2}\\\n{BLANK * 2}'\n", views.check_text)
        self.assertEqual(f"x = '{BLANK * 6}'\n", views.regex_view)

    def test_fstring_literal_blanked_expression_kept(self):
        views = mask_code('x = f"ab{y}cd"\n')

        self.assertEqual(f'x = f"{BLANK * 2}{{y}}{BLANK * 2}"\n', views.regex_view)

    def test_fstring_doubled_braces_are_blanked_source_chars(self):
        views = mask_code('x = f"{{a}}"\n')

        self.assertEqual(f'x = f"{BLANK * 5}"\n', views.regex_view)

    def test_fstring_format_spec_is_blanked(self):
        views = mask_code('x = f"{y:>10}"\n')

        self.assertEqual(f'x = f"{{y:{BLANK * 3}}}"\n', views.regex_view)

    def test_large_input_is_masked(self):
        code = 'x = "abc"  # note\n' * 50_000

        views = mask_code(code)

        self.assertTrue(views.masked, views.reason)
        self.assertEqual(len(code), len(views.regex_view))
        self.assertNotIn("abc", views.regex_view)

    def test_size_constant(self):
        self.assertEqual(4 * 1024 * 1024, MAX_VALIDATED_CODE_CHARS)


@unittest.skipUnless(sys.version_info >= (3, 12), "nested same-quote f-strings need Python 3.12")
class TestNestedFStrings(unittest.TestCase):
    def test_nested_same_quote_fstring(self):
        code = _with_real_call(f'x = f"a {{f"b {DATA} {{y}}"}} c"')

        views = mask_code(code)

        self.assertTrue(views.masked, views.reason)
        self.assertNotIn(DATA, views.regex_view)
        self.assertIn("{y}", views.regex_view)
        self.assertIn("os.system(", views.regex_view)


class TestFailClosedFallback(unittest.TestCase):
    """Any doubt returns the unmasked canonical text and logs a reason, never the code."""

    SECRET = "SECRET_TOKEN_VALUE"

    def _assert_fallback(self, code: str, views: MaskedViews, logs) -> None:
        self.assertFalse(views.masked)
        self.assertIsNotNone(views.reason)
        self.assertEqual(code, views.regex_view)
        self.assertEqual(code, views.check_text)
        output = "\n".join(logs.output)
        self.assertIn("WARNING", output)
        self.assertIn(views.reason, output)
        self.assertNotIn(self.SECRET, output)

    def test_tokenize_raising(self):
        code = f'x = "{self.SECRET}"\n'

        with patch("tokenize.generate_tokens", side_effect=tokenize.TokenError("boom", (1, 0))):
            with self.assertLogs(MASKER_LOGGER, level="WARNING") as logs:
                views = mask_code(code)

        self._assert_fallback(code, views, logs)

    def test_unterminated_construct_falls_back(self):
        code = f'x = ("{self.SECRET}"\n'

        with self.assertLogs(MASKER_LOGGER, level="WARNING") as logs:
            views = mask_code(code)

        self._assert_fallback(code, views, logs)

    def test_unknown_token_type(self):
        code = f'x = "{self.SECRET}"\n'
        fake = tokenize.TokenInfo(9999, "x", (1, 0), (1, 1), code)

        with patch.dict(tokenize.tok_name, {9999: "TSTRING_MIDDLE"}):
            with patch("tokenize.generate_tokens", return_value=iter([fake])):
                with self.assertLogs(MASKER_LOGGER, level="WARNING") as logs:
                    views = mask_code(code)

        self._assert_fallback(code, views, logs)
        self.assertIn("TSTRING_MIDDLE", views.reason)

    def test_unregistered_token_type(self):
        code = f'x = "{self.SECRET}"\n'
        fake = tokenize.TokenInfo(98765, "x", (1, 0), (1, 1), code)

        with patch("tokenize.generate_tokens", return_value=iter([fake])):
            with self.assertLogs(MASKER_LOGGER, level="WARNING") as logs:
                views = mask_code(code)

        self._assert_fallback(code, views, logs)

    def test_length_mismatch(self):
        code = f'x = "{self.SECRET}"\n'

        with patch.object(code_masker, "_blank_spans", return_value="short"):
            with self.assertLogs(MASKER_LOGGER, level="WARNING") as logs:
                views = mask_code(code)

        self._assert_fallback(code, views, logs)

    def test_masked_text_fails_ast_parse(self):
        code = f'x = = "{self.SECRET}"\n'

        with self.assertLogs(MASKER_LOGGER, level="WARNING") as logs:
            views = mask_code(code)

        self._assert_fallback(code, views, logs)

    def test_masked_text_tokenizes_differently(self):
        code = f'x = "{self.SECRET}"\n'

        def shifted(text, spans, keep_structure):
            return text.replace("x =", "x  ", 1) if keep_structure else text

        with patch.object(code_masker, "_blank_spans", side_effect=shifted):
            with self.assertLogs(MASKER_LOGGER, level="WARNING") as logs:
                views = mask_code(code)

        self._assert_fallback(code, views, logs)

    def test_string_token_with_fstring_prefix(self):
        code = f'x = f"{self.SECRET}"\n'
        fake = tokenize.TokenInfo(tokenize.STRING, f'f"{self.SECRET}"', (1, 4), (1, 4 + 3 + len(self.SECRET)), code)

        with patch("tokenize.generate_tokens", return_value=iter([fake])):
            with self.assertLogs(MASKER_LOGGER, level="WARNING") as logs:
                views = mask_code(code)

        self._assert_fallback(code, views, logs)

    def test_string_token_positions_disagree_with_text(self):
        code = f'x = "{self.SECRET}"\n'
        fake = tokenize.TokenInfo(tokenize.STRING, '"other"', (1, 4), (1, 11), code)

        with patch("tokenize.generate_tokens", return_value=iter([fake])):
            with self.assertLogs(MASKER_LOGGER, level="WARNING") as logs:
                views = mask_code(code)

        self._assert_fallback(code, views, logs)


if __name__ == "__main__":
    unittest.main()
