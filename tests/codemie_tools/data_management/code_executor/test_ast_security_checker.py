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

"""Tests for AST-based security checker."""

import pytest
from llm_sandbox.security import SecurityIssueSeverity

from codemie_tools.data_management.code_executor import ast_security_checker
from codemie_tools.data_management.code_executor.ast_security_checker import check_code_with_ast
from codemie_tools.data_management.code_executor.security_violation import LocatedViolation


class TestDynamicImportDetection:
    """Test detection of __import__() calls."""

    def test_direct_import(self):
        """Direct __import__ call should be blocked."""
        code = '__import__("os")'
        is_safe, violations = check_code_with_ast(code, SecurityIssueSeverity.LOW)

        assert not is_safe
        assert len(violations) == 1
        assert "Dynamic import not allowed" in violations[0].description

    def test_import_with_variable(self):
        """__import__ with variable should be blocked."""
        code = 'module_name = "os"\n__import__(module_name)'
        is_safe, violations = check_code_with_ast(code, SecurityIssueSeverity.LOW)

        assert not is_safe
        assert len(violations) == 1
        assert "Dynamic import not allowed" in violations[0].description

    def test_import_with_string_concat(self):
        """__import__ with string concatenation should be blocked."""
        code = '__import__("o" + "s")'
        is_safe, violations = check_code_with_ast(code, SecurityIssueSeverity.LOW)

        assert not is_safe
        assert len(violations) == 1
        assert "Dynamic import not allowed" in violations[0].description


class TestCodeExecutionDetection:
    """Test detection of exec/eval/compile calls."""

    def test_exec_call(self):
        """exec() call should be blocked."""
        code = 'exec("import os")'
        is_safe, violations = check_code_with_ast(code, SecurityIssueSeverity.LOW)

        assert not is_safe
        assert len(violations) == 1
        assert "exec() not allowed" in violations[0].description

    def test_eval_call(self):
        """eval() call should be blocked."""
        code = 'eval("1 + 1")'
        is_safe, violations = check_code_with_ast(code, SecurityIssueSeverity.LOW)

        assert not is_safe
        assert len(violations) == 1
        assert "eval() not allowed" in violations[0].description

    def test_compile_call(self):
        """compile() call should be blocked."""
        code = 'compile("import os", "<string>", "exec")'
        is_safe, violations = check_code_with_ast(code, SecurityIssueSeverity.LOW)

        assert not is_safe
        assert len(violations) == 1
        assert "compile() not allowed" in violations[0].description


class TestBuiltinsAccess:
    """Test detection of __builtins__ access."""

    def test_builtins_attribute_access(self):
        """Direct __builtins__ attribute access should be blocked."""
        code = '__builtins__.__import__'
        is_safe, violations = check_code_with_ast(code, SecurityIssueSeverity.LOW)

        assert not is_safe
        assert len(violations) == 1
        assert "__builtins__.__import__ not allowed" in violations[0].description

    def test_getattr_builtins(self):
        """getattr(__builtins__, ...) should be blocked."""
        code = 'getattr(__builtins__, "__import__")'
        is_safe, violations = check_code_with_ast(code, SecurityIssueSeverity.LOW)

        assert not is_safe
        assert len(violations) == 1
        assert "getattr(__builtins__, '__import__') not allowed" in violations[0].description

    def test_getattr_builtins_with_variable(self):
        """getattr(__builtins__, var) should be blocked."""
        code = 'attr = "__import__"\ngetattr(__builtins__, attr)'
        is_safe, violations = check_code_with_ast(code, SecurityIssueSeverity.LOW)

        assert not is_safe
        assert len(violations) == 1
        assert "getattr(__builtins__, '<dynamic>') not allowed" in violations[0].description


class TestSeverityThreshold:
    """Hardcoded-HIGH bypass detections (__import__, exec/eval/compile, __builtins__ access)
    are intentionally unconditional: they block at every configured threshold."""

    def test_safe_threshold_blocks_bypass_technique(self):
        is_safe, violations = check_code_with_ast('__import__("os")', SecurityIssueSeverity.SAFE)
        assert not is_safe and len(violations) >= 1

    def test_low_threshold_blocks_bypass_technique(self):
        is_safe, violations = check_code_with_ast('__import__("os")', SecurityIssueSeverity.LOW)
        assert not is_safe and len(violations) >= 1

    def test_medium_threshold_blocks_bypass_technique(self):
        is_safe, violations = check_code_with_ast('__import__("os")', SecurityIssueSeverity.MEDIUM)
        assert not is_safe and len(violations) >= 1

    def test_high_threshold_blocks_bypass_technique(self):
        is_safe, violations = check_code_with_ast('__import__("os")', SecurityIssueSeverity.HIGH)
        assert not is_safe and len(violations) >= 1

    def test_safe_threshold_allows_non_bypass_code(self):
        """SAFE must not flag ordinary code that triggers no bypass detection."""
        is_safe, violations = check_code_with_ast("x = 1 + 2\nprint(x)", SecurityIssueSeverity.SAFE)
        assert is_safe and violations == []


class TestSafeCode:
    """Test that safe code passes validation."""

    def test_safe_arithmetic(self):
        """Simple arithmetic should be allowed."""
        code = 'x = 1 + 2'
        is_safe, violations = check_code_with_ast(code, SecurityIssueSeverity.LOW)

        assert is_safe
        assert len(violations) == 0

    def test_safe_function_def(self):
        """Function definitions should be allowed."""
        code = 'def foo():\n    return 42'
        is_safe, violations = check_code_with_ast(code, SecurityIssueSeverity.LOW)

        assert is_safe
        assert len(violations) == 0

    def test_safe_list_comprehension(self):
        """List comprehensions should be allowed."""
        code = '[x**2 for x in range(10)]'
        is_safe, violations = check_code_with_ast(code, SecurityIssueSeverity.LOW)

        assert is_safe
        assert len(violations) == 0

    def test_safe_standard_import(self):
        """Standard imports are handled by regex layer, should pass AST."""
        code = 'import sys'
        is_safe, violations = check_code_with_ast(code, SecurityIssueSeverity.LOW)

        # AST layer doesn't block standard imports (that's regex layer's job)
        assert is_safe
        assert len(violations) == 0


class TestSyntaxErrors:
    """Test handling of syntax errors."""

    def test_invalid_syntax(self):
        """Invalid Python syntax should be caught."""
        code = 'import os ['
        is_safe, violations = check_code_with_ast(code, SecurityIssueSeverity.LOW)

        assert not is_safe
        assert len(violations) == 1
        assert "Invalid Python syntax" in violations[0].description

    def test_incomplete_code(self):
        """Incomplete code should be caught."""
        code = 'def foo('
        is_safe, violations = check_code_with_ast(code, SecurityIssueSeverity.LOW)

        assert not is_safe
        assert len(violations) == 1
        assert "Invalid Python syntax" in violations[0].description


class TestComplexScenarios:
    """Test complex real-world scenarios."""

    def test_nested_calls(self):
        """Nested dangerous calls should all be detected."""
        code = 'exec(__import__("os").popen("whoami").read())'
        is_safe, violations = check_code_with_ast(code, SecurityIssueSeverity.LOW)

        assert not is_safe
        # Should detect both exec and __import__
        assert len(violations) >= 2
        descriptions = [v.description for v in violations]
        assert any("exec() not allowed" in d for d in descriptions)
        assert any("Dynamic import not allowed" in d for d in descriptions)

    def test_obfuscated_import(self):
        """Obfuscated import patterns should be detected."""
        code = '''
parts = ["o", "s"]
name = "".join(parts)
mod = __import__(name)
'''
        is_safe, violations = check_code_with_ast(code, SecurityIssueSeverity.LOW)

        assert not is_safe
        assert len(violations) >= 1
        assert any("Dynamic import not allowed" in v.description for v in violations)

    def test_getattr_chain(self):
        """Chain of getattr calls with __builtins__ should be detected."""
        code = 'getattr(__builtins__, "__import__")("os")'
        is_safe, violations = check_code_with_ast(code, SecurityIssueSeverity.LOW)

        assert not is_safe
        # Should detect getattr(__builtins__, ...) and __import__
        descriptions = [v.description for v in violations]
        assert any("getattr(__builtins__" in d for d in descriptions)

    def test_multiple_violations_in_one_line(self):
        """Multiple violations in one statement should all be detected."""
        code = 'exec(__import__(chr(111) + chr(115)))'
        is_safe, violations = check_code_with_ast(code, SecurityIssueSeverity.LOW)

        assert not is_safe
        assert len(violations) == 2


class TestViolationDetails:
    """Test violation metadata."""

    def test_violation_includes_line_number(self):
        """Violations should include line numbers."""
        code = 'x = 1\n__import__("os")'
        is_safe, violations = check_code_with_ast(code, SecurityIssueSeverity.LOW)

        assert not is_safe
        assert len(violations) == 1
        # Line number should be in the SecurityPattern pattern field (node type)
        assert violations[0].pattern == "Call"

    def test_violation_includes_severity(self):
        """Violations should include severity level."""
        code = '__import__("os")'
        is_safe, violations = check_code_with_ast(code, SecurityIssueSeverity.LOW)

        assert not is_safe
        assert len(violations) == 1
        assert violations[0].severity == SecurityIssueSeverity.HIGH


def _check(code: str):
    return check_code_with_ast(code, SecurityIssueSeverity.LOW)


class TestLocatedViolations:
    """Violations carry a 1-based line, a CHARACTER column and the matched fragment."""

    def test_violation_is_located_violation(self):
        _, violations = _check("x = 1\n__import__('os')")

        assert isinstance(violations[0], LocatedViolation)
        assert violations[0].pattern == "Call"
        assert (violations[0].line, violations[0].column) == (2, 1)
        assert violations[0].fragment == "__import__('os')"

    def test_column_is_character_based_after_non_ascii_prefix(self):
        # "é" is 2 UTF-8 bytes and the emoji is 4: a byte offset would be 17, not 13.
        code = "s = 'é😀'; x = exec('a')"
        _, violations = _check(code)

        assert len(violations) == 1
        assert violations[0].line == 1
        assert violations[0].column == code.index("exec") + 1
        assert violations[0].fragment == "exec('a')"

    def test_line_is_one_based_with_lf_only_line_table(self):
        # U+2028 is not a line break for the line table (and not for Python either).
        code = "s = 'a" + chr(0x2028) + "b'\n\nx = (eval('1'))"
        _, violations = _check(code)

        assert (violations[0].line, violations[0].column) == (3, 6)

    def test_crlf_and_lone_cr_count_as_one_line_break(self):
        _, violations = _check("x = 1\r\ny = 2\rexec('a')")

        assert (violations[0].line, violations[0].column) == (3, 1)

    def test_fragment_is_capped_and_control_characters_escaped(self):
        code = "exec('" + "a" * 500 + "\\n')"
        _, violations = _check(code)

        assert len(violations[0].fragment) <= 80
        assert violations[0].fragment.startswith("exec('aaaa")

    def test_multiline_fragment_has_no_raw_newline(self):
        _, violations = _check("exec(\n    'a'\n)")

        assert "\n" not in violations[0].fragment
        assert violations[0].fragment.startswith("exec(\\x0a")

    def test_attribute_access_is_located(self):
        _, violations = _check("y = 2\nz = __builtins__.open")

        assert (violations[0].line, violations[0].column) == (2, 5)
        assert violations[0].fragment == "__builtins__.open"


class TestViolationCap:
    """CR-002: recording stops at a small maximum, and non-ASCII columns stay exact."""

    def test_recording_stops_at_the_cap(self):
        code = "eval(1)\n" * 500

        is_safe, violations = _check(code)

        assert is_safe is False
        assert len(violations) == 100
        assert [v.line for v in violations] == list(range(1, 101))

    def test_many_violations_on_one_non_ascii_line_keep_exact_columns(self):
        code = "é = 1; " + "eval(1); " * 300 + "\n"

        is_safe, violations = _check(code)

        assert is_safe is False
        assert len(violations) == 100
        assert violations[0].column == code.index("eval") + 1
        assert violations[99].column == code.index("eval") + 1 + 99 * len("eval(1); ")
        assert {v.fragment for v in violations} == {"eval(1)"}

    def test_non_ascii_line_with_multibyte_characters_between_violations(self):
        code = "eval(1); '😀é'; eval(2)\n"

        _, violations = _check(code)

        assert [v.column for v in violations] == [1, code.index("eval(2)") + 1]


class TestFailClosedErrors:
    """Syntax errors, depth and memory failures never raise: they are HIGH violations."""

    def test_syntax_error_has_line_and_column(self):
        is_safe, violations = _check("x = 1\nimport os [")

        assert not is_safe
        assert len(violations) == 1
        assert isinstance(violations[0], LocatedViolation)
        assert violations[0].severity == SecurityIssueSeverity.HIGH
        assert violations[0].pattern == "<syntax-error>"
        assert "Invalid Python syntax" in violations[0].description
        assert violations[0].line == 2
        assert violations[0].column >= 1

    def test_deep_expression_does_not_raise_recursion_error(self):
        code = "a" + "+a" * 100000

        is_safe, violations = _check(code)

        assert not is_safe
        assert violations[-1].severity == SecurityIssueSeverity.HIGH
        assert isinstance(violations[-1], LocatedViolation)
        assert violations[-1].line >= 1 and violations[-1].column >= 1

    def test_deep_nesting_in_visit_is_high_violation(self, monkeypatch):
        """RecursionError raised while visiting (not only while parsing) is also caught."""
        monkeypatch.setattr(ast_security_checker.CodeExecutorSecurityChecker, "visit", _raise_recursion)

        is_safe, violations = _check("x = 1")

        assert not is_safe
        assert violations[-1].severity == SecurityIssueSeverity.HIGH

    def test_memory_error_in_parse_is_high_violation(self, monkeypatch):
        def boom(*args, **kwargs):
            raise MemoryError

        monkeypatch.setattr(ast_security_checker.ast, "parse", boom)

        is_safe, violations = _check("x = 1")

        assert not is_safe
        assert len(violations) == 1
        assert violations[0].severity == SecurityIssueSeverity.HIGH

    def test_null_byte_is_high_violation(self):
        is_safe, violations = _check("x = 1\x00")

        assert not is_safe
        assert len(violations) == 1
        assert violations[0].severity == SecurityIssueSeverity.HIGH

    def test_failure_log_does_not_contain_code(self, caplog):
        marker = "SENSITIVE_FRAGMENT_42"
        with caplog.at_level("DEBUG"):
            _check(f"{marker} [")
            _check(f"exec('{marker}')")

        assert marker not in caplog.text


def _raise_recursion(self, node):
    raise RecursionError


class TestBuiltinsLiteralName:
    """A str or bytes constant equal to `__builtins__` after strip and lower-case is HIGH in any position."""

    @pytest.mark.parametrize(
        "code",
        [
            "f('__builtins__')",
            "d = {'__builtins__': 1}",
            "x = d['__builtins__']",
            "globals().get('__builtins__')",
            "x = '__builtins__'",
            'x = "__builtins__"',
        ],
    )
    def test_whole_value_literal_is_flagged(self, code):
        is_safe, violations = _check(code)

        assert not is_safe
        assert len(violations) == 1
        assert violations[0].pattern == "Constant"
        assert violations[0].severity == SecurityIssueSeverity.HIGH
        assert "__builtins__" in violations[0].description

    def test_literal_is_located(self):
        prefix = "é = 1; x = globals().get("
        _, violations = _check(prefix + "'__builtins__')")

        assert violations[0].line == 1
        assert violations[0].column == len(prefix) + 1
        assert violations[0].fragment == "'__builtins__'"

    @pytest.mark.parametrize(
        "code",
        [
            "x = ' __builtins__'",
            "x = '__builtins__ '",
            "x = '\\n\\t__builtins__\\n'",
            "x = '__BUILTINS__'",
            "x = ' __Builtins__ '",
            "g = globals()[' __builtins__'.strip()]",
            "g = globals()[b'__builtins__'.decode()]",
            "x = b' __BUILTINS__ '",
        ],
    )
    def test_padded_or_cased_name_is_flagged(self, code):
        """The regex layer no longer sees string content, so padding, case and the bytes form must still be caught."""
        is_safe, violations = _check(code)

        assert not is_safe
        assert [v.pattern for v in violations] == ["Constant"]

    @pytest.mark.parametrize(
        "code",
        [
            "x = 'see __builtins__ docs'",
            "x = '{\"note\": \"uses __builtins__ here\"}'",
            "x = '[\"__builtins__\"]'",
            "x = 'getattr(__builtins__, \"exec\")'",
            "x = '__builtins__x'",
            "x = b'see __builtins__ docs'",
        ],
    )
    def test_text_that_only_mentions_the_name_is_not_flagged(self, code):
        """Injected JSON is one string constant; mentioning the word in it must not reject the node (AC 1)."""
        is_safe, violations = _check(code)

        assert is_safe
        assert violations == []

    @pytest.mark.parametrize("code", ["x = '__builtins'", "x = 'builtins'", "x = 1", "x = b'builtins'", "x = None"])
    def test_strings_without_the_word_are_not_flagged(self, code):
        is_safe, violations = _check(code)

        assert is_safe
        assert violations == []

    def test_import_literal_name_is_not_flagged(self):
        """D5: no literal-name rule for __import__."""
        is_safe, violations = _check('name = "__import__"\nif name == "__import__":\n    pass')

        assert is_safe
        assert violations == []


class TestVisitCallRegression:
    """The call and attribute rules keep working, including inside f-string expressions."""

    @pytest.mark.parametrize(
        "code, expected",
        [
            ("exec('a')", "exec() not allowed"),
            ("eval('a')", "eval() not allowed"),
            ("compile('a', 'b', 'exec')", "compile() not allowed"),
            ("__import__('os')", "Dynamic import not allowed"),
            ("getattr(__builtins__, 'open')", "getattr(__builtins__, 'open') not allowed"),
            ("__builtins__.open", "Access to __builtins__.open not allowed"),
        ],
    )
    def test_rule_still_flags(self, code, expected):
        _, violations = _check(code)

        assert any(expected in v.description for v in violations)

    @pytest.mark.parametrize(
        "code, expected",
        [
            ("f'{exec(\"a\")}'", "exec() not allowed"),
            ("f'x {eval(\"a\")} y'", "eval() not allowed"),
            ("f'{__import__(\"os\")}'", "Dynamic import not allowed"),
            ("f'{__builtins__.open}'", "Access to __builtins__.open not allowed"),
        ],
    )
    def test_rule_flags_inside_fstring_expression(self, code, expected):
        _, violations = _check(code)

        assert any(expected in v.description for v in violations)
        assert all(v.line == 1 and v.column >= 1 for v in violations)

    def test_fstring_literal_text_alone_is_not_flagged(self):
        is_safe, _ = _check("x = f'exec( is only text {1 + 1}'")

        assert is_safe

    def test_known_miss_comma_import(self):
        """`import os, subprocess` is a regex-layer concern: the AST layer does not flag it."""
        is_safe, violations = _check("import os, subprocess")

        assert is_safe
        assert violations == []
