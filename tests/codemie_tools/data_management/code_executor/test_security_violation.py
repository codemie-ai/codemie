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

"""Tests for the located violation type, canonical text and locator helpers."""

import unittest
from unittest.mock import MagicMock

from llm_sandbox.security import SecurityIssueSeverity, SecurityPattern

from codemie_tools.data_management.code_executor.security_violation import (
    LocatedViolation,
    canonicalize,
    clip_fragment,
    format_policy_denial,
    format_violation,
    line_starts,
    offset_to_line_col,
)


def _located(**overrides) -> LocatedViolation:
    values = {
        "pattern": "p",
        "description": "d",
        "severity": SecurityIssueSeverity.HIGH,
        "fragment": "f",
        "line": 2,
        "column": 3,
    }
    values.update(overrides)
    return LocatedViolation(**values)


def _bare_violation(severity_name: str = "HIGH", description: str = "d") -> MagicMock:
    violation = MagicMock()
    violation.severity.name = severity_name
    violation.description = description
    return violation


class TestLocatedViolation(unittest.TestCase):
    def test_is_a_security_pattern_with_location_fields(self):
        violation = _located()

        self.assertIsInstance(violation, SecurityPattern)
        self.assertEqual(violation.fragment, "f")
        self.assertEqual(violation.line, 2)
        self.assertEqual(violation.column, 3)

    def test_location_fields_default_to_empty(self):
        violation = LocatedViolation(pattern="p", description="d", severity=SecurityIssueSeverity.LOW)

        self.assertEqual((violation.fragment, violation.line, violation.column), ("", 0, 0))


class TestCanonicalize(unittest.TestCase):
    def test_crlf_and_lone_cr_become_lf(self):
        self.assertEqual(canonicalize("a\r\nb\rc"), "a\nb\nc")

    def test_other_line_separators_are_left_alone(self):
        text = "a\x0cb\x85c\u2028d"

        self.assertEqual(canonicalize(text), text)


class TestLineLocator(unittest.TestCase):
    def test_line_starts_splits_on_lf_only(self):
        self.assertEqual(line_starts("a\x0cb\nc"), [0, 4])

    def test_line_starts_ignores_unicode_line_separators(self):
        self.assertEqual(len(line_starts("a\u2028b\x85c")), 1)

    def test_line_starts_has_entry_after_trailing_newline(self):
        self.assertEqual(line_starts("ab\n"), [0, 3])

    def test_offset_to_line_col_is_one_based(self):
        starts = line_starts("ab\ncd\n")

        self.assertEqual(offset_to_line_col(starts, 0), (1, 1))
        self.assertEqual(offset_to_line_col(starts, 1), (1, 2))
        self.assertEqual(offset_to_line_col(starts, 2), (1, 3))
        self.assertEqual(offset_to_line_col(starts, 3), (2, 1))
        self.assertEqual(offset_to_line_col(starts, 4), (2, 2))
        self.assertEqual(offset_to_line_col(starts, 6), (3, 1))


class TestClipFragment(unittest.TestCase):
    def test_long_fragment_is_capped_at_80_characters(self):
        self.assertLessEqual(len(clip_fragment("x" * 200)), 80)

    def test_short_fragment_is_unchanged(self):
        self.assertEqual(clip_fragment("import os"), "import os")

    def test_newline_is_escaped(self):
        clipped = clip_fragment("a\nb")

        self.assertNotIn("\n", clipped)
        self.assertEqual(clipped, "a\\x0ab")

    def test_control_and_line_separator_characters_are_escaped(self):
        clipped = clip_fragment("a\x01\r\t\x7f\u2028\u2029b")

        self.assertEqual(clipped, "a\\x01\\x0d\\x09\\x7f\\u2028\\u2029b")

    def test_escaped_output_is_still_capped_without_splitting_an_escape(self):
        clipped = clip_fragment("\n" * 100)

        self.assertLessEqual(len(clipped), 80)
        self.assertEqual(len(clipped) % 4, 0)


class TestFormatting(unittest.TestCase):
    def test_located_violation_message(self):
        self.assertEqual(format_violation(_located()), "[HIGH] d at line 2, column 3 (rendered code): f")

    def test_bare_violation_formats_as_old_bullet_text(self):
        self.assertEqual(format_violation(_bare_violation()), "[HIGH] d")

    def test_policy_denial_for_bare_violations_is_byte_identical_to_old_output(self):
        violations = [_bare_violation("HIGH", "d1"), _bare_violation("LOW", "d2")]

        self.assertEqual(
            format_policy_denial(violations),
            "Code failed security validation (2 violation(s) detected):\n"
            "  • [HIGH] d1\n"
            "  • [LOW] d2"
            "\n\nPlease review your code and remove any restricted operations.",
        )

    def test_policy_denial_for_located_violation_uses_new_message_line(self):
        self.assertEqual(
            format_policy_denial([_located()]),
            "Code failed security validation (1 violation(s) detected):\n"
            "  • [HIGH] d at line 2, column 3 (rendered code): f"
            "\n\nPlease review your code and remove any restricted operations.",
        )
