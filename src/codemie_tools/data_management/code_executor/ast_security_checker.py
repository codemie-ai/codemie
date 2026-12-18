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

"""
AST-based security checker for code executor (JOBS mode structural layer).

Replaces regex-based pattern matching with AST analysis to detect bypass techniques
that evade static text analysis (e.g., __import__, string concatenation, chr() construction).

Pattern based on codemie/workflows/utils/safe_eval.py

Where the sandbox escape set is decided. Keep these in step when one changes:

1. YAML patterns: ``default_security_policies.yaml`` (next to this module) (regexes run on a masked
   view of the code by ``security_policies``; string and comment content is blanked).
2. YAML modules: the restricted-module lists in the same YAML (turned into import regexes).
3. This visitor: ``__import__(...)``, ``exec/eval/compile(...)``, ``getattr(__builtins__, ...)``,
   ``__builtins__.<attr>`` and any str or bytes constant equal to ``__builtins__`` after
   strip and lower-case (visit_Call,
   visit_Attribute, visit_Constant). It also rejects code that does not parse and code that
   exhausts the parser or visitor (RecursionError, MemoryError) as a HIGH violation.

Positions are 1-based; the line table splits on ``\\n`` only, after ``\\r\\n`` and ``\\r`` are
normalized, and the AST ``col_offset`` (UTF-8 bytes) is converted to a character column.
Neither the code nor a fragment of it is ever logged.
"""

import ast
import logging
from bisect import bisect_right
from itertools import accumulate
from typing import List

from llm_sandbox.security import SecurityIssueSeverity

from codemie_tools.data_management.code_executor.security_violation import (
    MAX_FRAGMENT_CHARS,
    LocatedViolation,
    canonicalize,
    clip_fragment,
    line_starts,
)

logger = logging.getLogger(__name__)

_BUILTINS_NAME = "__builtins__"

# The code is denied at the first violation; more only lengthen the message and the visit.
MAX_VIOLATIONS = 100


class _ViolationLimitReached(Exception):
    """Raised by the visitor to stop the walk once MAX_VIOLATIONS are recorded."""


class CodeExecutorSecurityChecker(ast.NodeVisitor):
    def __init__(self, severity_threshold: SecurityIssueSeverity, text: str = ""):
        self.violations: List[LocatedViolation] = []
        self.threshold = severity_threshold
        self._text = text
        self.starts = line_starts(text)
        self._byte_ends: dict[int, list[int]] = {}

    def visit_Call(self, node: ast.Call) -> None:
        """Check function calls for dangerous patterns."""

        # Detect: __import__(...)
        if isinstance(node.func, ast.Name):
            if node.func.id == "__import__":
                self._add_violation(
                    node,
                    "Dynamic import not allowed",
                    SecurityIssueSeverity.HIGH,
                )

            # Detect: exec(...), eval(...), compile(...)
            elif node.func.id in ["exec", "eval", "compile"]:
                self._add_violation(
                    node,
                    f"{node.func.id}() not allowed",
                    SecurityIssueSeverity.HIGH,
                )

            # Detect: getattr(...)
            elif node.func.id == "getattr":
                self._check_getattr_call(node)

        # Continue visiting child nodes
        self.generic_visit(node)

    def visit_Attribute(self, node: ast.Attribute) -> None:
        """Check attribute access for __builtins__ access."""

        # Detect: __builtins__.__import__ or __builtins__.anything
        if isinstance(node.value, ast.Name) and node.value.id == _BUILTINS_NAME:
            self._add_violation(
                node,
                f"Access to __builtins__.{node.attr} not allowed",
                SecurityIssueSeverity.HIGH,
            )

        self.generic_visit(node)

    def visit_Constant(self, node: ast.Constant) -> None:
        """Flag a str or bytes constant that is ``__builtins__`` once stripped and lower-cased.

        The regex layer no longer sees string content, so ``globals()[" __builtins__".strip()]``
        would otherwise pass. Longer text that only mentions the word (injected JSON) is left alone.
        """
        value = node.value
        if isinstance(value, str):
            is_builtins = value.strip().lower() == _BUILTINS_NAME
        elif isinstance(value, bytes):
            is_builtins = value.strip().lower() == _BUILTINS_NAME.encode()
        else:
            is_builtins = False
        if is_builtins:
            self._add_violation(
                node,
                "String literal '__builtins__' not allowed",
                SecurityIssueSeverity.HIGH,
            )

    def _check_getattr_call(self, node: ast.Call) -> None:
        """Check getattr() calls for dangerous patterns."""

        if len(node.args) < 2:
            return

        first_arg = node.args[0]
        second_arg = node.args[1]

        # Detect: getattr(__builtins__, ...)
        if isinstance(first_arg, ast.Name) and first_arg.id == _BUILTINS_NAME:
            attr_name = self._extract_string_value(second_arg)
            self._add_violation(
                node,
                f"getattr(__builtins__, '{attr_name}') not allowed",
                SecurityIssueSeverity.HIGH,
            )

    def _extract_string_value(self, node: ast.AST) -> str:
        """Extract string value from a node if possible."""
        if isinstance(node, ast.Constant) and isinstance(node.value, str):
            return node.value
        return "<dynamic>"

    def _line_text(self, lineno: int) -> str:
        start = self.starts[lineno - 1]
        end = self.starts[lineno] - 1 if lineno < len(self.starts) else len(self._text)
        return self._text[start:end]

    def _line_byte_ends(self, lineno: int, line: str) -> list[int]:
        """Cumulative UTF-8 byte end of every character of a non-ASCII line, built once per line."""
        byte_ends = self._byte_ends.get(lineno)
        if byte_ends is None:
            byte_ends = list(accumulate(len(char.encode("utf-8")) for char in line))
            self._byte_ends[lineno] = byte_ends
        return byte_ends

    def _offset(self, lineno: int, byte_col: int) -> int:
        """Absolute character offset of an AST (line, UTF-8 byte column) position."""
        lineno = min(max(lineno, 1), len(self.starts))
        line = self._line_text(lineno)
        # Non-ASCII: count characters whose encoding ends at or before the byte column (a split one is dropped).
        char_col = byte_col if line.isascii() else bisect_right(self._line_byte_ends(lineno, line), max(byte_col, 0))
        return self.starts[lineno - 1] + min(max(char_col, 0), len(line))

    def _locate(self, node: ast.AST) -> tuple[int, int, str]:
        """Return (line, character column, fragment) for a node; the span is the node itself."""
        lineno = getattr(node, "lineno", None)
        if lineno is None:
            return 1, 1, ""
        start = self._offset(lineno, getattr(node, "col_offset", 0))
        end = start + MAX_FRAGMENT_CHARS
        end_lineno = getattr(node, "end_lineno", None)
        end_col = getattr(node, "end_col_offset", None)
        if end_lineno is not None and end_col is not None:
            end = min(end, self._offset(end_lineno, end_col))
        line = min(max(lineno, 1), len(self.starts))
        return line, start - self.starts[line - 1] + 1, clip_fragment(self._text[start:end])

    def _add_violation(self, node: ast.AST, description: str, severity: SecurityIssueSeverity) -> None:
        """Add a security violation.

        All violations this checker raises (dynamic __import__, exec/eval/compile,
        __builtins__ access) are hardcoded SecurityIssueSeverity.HIGH sandbox-escape
        vectors, so they are intentionally recorded unconditionally, at every
        configured threshold. `self.threshold` is kept on the instance for
        signature/documentation continuity but is no longer branched on here.
        """
        line, column, fragment = self._locate(node)
        violation = LocatedViolation(
            pattern=type(node).__name__,
            description=description,
            severity=severity,
            fragment=fragment,
            line=line,
            column=column,
        )
        self.violations.append(violation)
        logger.debug(f"AST violation detected: {description} at {line}:{column}")
        if len(self.violations) >= MAX_VIOLATIONS:
            raise _ViolationLimitReached


def _failure(pattern: str, description: str, line: int = 1, column: int = 1, fragment: str = "") -> LocatedViolation:
    return LocatedViolation(
        pattern=pattern,
        description=description,
        severity=SecurityIssueSeverity.HIGH,
        fragment=fragment,
        line=line,
        column=column,
    )


def _syntax_failure(error: SyntaxError, text: str, starts: List[int]) -> LocatedViolation:
    line = min(max(error.lineno or 1, 1), len(starts))
    column = max(error.offset or 1, 1)
    line_text = text[starts[line - 1] : starts[line] - 1 if line < len(starts) else len(text)]
    fragment = clip_fragment(line_text[column - 1 : column - 1 + MAX_FRAGMENT_CHARS])
    logger.warning(f"Syntax error in code at {line}:{column}")
    return _failure("<syntax-error>", f"Invalid Python syntax: {error}", line, column, fragment)


def _resource_failure(error: BaseException) -> LocatedViolation:
    """Fail-closed HIGH violation for a parser or visitor that could not finish."""
    if isinstance(error, RecursionError):
        logger.warning("AST check aborted: recursion limit reached")
        return _failure("<recursion-limit>", "Code is too deeply nested to validate")
    if isinstance(error, MemoryError):
        logger.warning("AST check aborted: out of memory")
        return _failure("<memory-limit>", "Code is too large or complex to validate")
    logger.warning("AST check aborted: source could not be parsed")
    return _failure("<invalid-source>", "Code could not be parsed for validation")


def check_code_with_ast(code: str, severity_threshold: SecurityIssueSeverity) -> tuple[bool, list[LocatedViolation]]:
    """
    Check Python code using AST analysis for security violations.

    Args:
        code: Python code to analyze
        severity_threshold: Retained for signature continuity only. This checker's
            hardcoded sandbox-escape detections (dynamic __import__, exec/eval/compile,
            __builtins__ access) are recorded unconditionally regardless of this value —
            see CodeExecutorSecurityChecker._add_violation. It does not gate which
            violations are reported.

    Returns:
        tuple: (is_safe, violations) where is_safe is False if violations were found.
        Violations carry a 1-based line, a character column and a clipped fragment.
        Never raises for hostile input: a syntax error, a null byte, RecursionError or
        MemoryError becomes a HIGH violation (fail closed).
    """

    text = canonicalize(code)
    checker = CodeExecutorSecurityChecker(severity_threshold, text)

    try:
        tree = ast.parse(text)
    except SyntaxError as e:
        return False, [_syntax_failure(e, text, checker.starts)]
    except (ValueError, RecursionError, MemoryError) as e:
        return False, [_resource_failure(e)]

    try:
        checker.visit(tree)
    except _ViolationLimitReached:
        logger.info(f"AST security check stopped at {MAX_VIOLATIONS} violations")
    except (ValueError, RecursionError, MemoryError) as e:
        checker.violations.append(_resource_failure(e))

    violations = checker.violations
    is_safe = len(violations) == 0

    if not is_safe:
        logger.info(f"AST security check failed: {len(violations)} violation(s) detected")

    return is_safe, violations
