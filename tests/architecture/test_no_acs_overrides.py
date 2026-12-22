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

from __future__ import annotations

import ast
from functools import cache
from pathlib import Path

import pytest

from codemie_acs.api import Authorized, Visible

TESTS_ROOT = Path(__file__).resolve().parents[1]
SRC_ROOT = TESTS_ROOT.parent / "src"
ACS_TESTS = TESTS_ROOT / "codemie_acs"
FORM_CLASSES = frozenset({Authorized.__name__, Visible.__name__})
SEAM_MODULE = "codemie_acs.testing"
SEAM_FILE = SRC_ROOT / "codemie_acs" / "testing.py"


def _name(node: ast.AST) -> str | None:
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute):
        return node.attr
    return None


def _is_form(node: ast.AST) -> bool:
    return isinstance(node, ast.Call) and _name(node.func) in FORM_CLASSES


def _python_files(root: Path):
    return sorted(p for p in root.rglob("*.py") if "__pycache__" not in p.parts)


@cache
def acs_dependencies() -> frozenset[str]:
    return frozenset(
        _name(target)
        for path in _python_files(SRC_ROOT)
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8")))
        if isinstance(node, ast.Assign | ast.AnnAssign) and _is_form(node.value)
        for target in (node.targets if isinstance(node, ast.Assign) else [node.target])
        if _name(target)
    )


def _is_overrides(node: ast.AST) -> bool:
    return _name(node) == "dependency_overrides"


def _override_keys(tree: ast.AST) -> list[ast.AST]:
    keys: list[ast.AST] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Subscript) and _is_overrides(node.value):
            keys.append(node.slice)
        elif isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and _is_overrides(node.func.value):
            keys.extend(node.args[:1] if node.func.attr in {"pop", "get", "setdefault"} else [])
            for arg in node.args:
                keys.extend(k for k in getattr(arg, "keys", []) if k is not None)
        elif isinstance(node, ast.Assign) and any(_is_overrides(t) for t in node.targets):
            keys.extend(k for k in getattr(node.value, "keys", []) if k is not None)
    return keys


def acs_override_lines(source: str) -> list[int]:
    return [
        key.lineno for key in _override_keys(ast.parse(source)) if _is_form(key) or _name(key) in acs_dependencies()
    ]


def _is_acs_testing_import(node: ast.AST) -> bool:
    if isinstance(node, ast.Import):
        return any(a.name == SEAM_MODULE or a.name.startswith(SEAM_MODULE + ".") for a in node.names)
    if isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
        return (
            node.module == SEAM_MODULE
            or node.module.startswith(SEAM_MODULE + ".")
            or (node.module == "codemie_acs" and any(a.name == "testing" for a in node.names))
        )
    return False


def test_acs_dependencies_are_known() -> None:
    assert {"assistant_read_access", "assistant_list_access"} <= acs_dependencies()


@pytest.mark.parametrize(
    "source,expected",
    [
        ("app.dependency_overrides[assistant_read_access] = x\n", [1]),
        ("app.dependency_overrides[security.assistant_read_access] = x\n", [1]),
        ("app.dependency_overrides.update({assistant_read_access: x})\n", [1]),
        ("app.dependency_overrides.pop(assistant_read_access)\n", [1]),
        ("app.dependency_overrides = {assistant_read_access: x}\n", [1]),
        ('app.dependency_overrides[Authorized(A, "assistant.read", nf, d)] = x\n', [1]),
        ('app.dependency_overrides[Visible("assistant", A, op, unless)] = x\n', [1]),
        ("app.dependency_overrides[authenticate] = x\n", []),
    ],
)
def test_detector_finds_acs_override_keys(source: str, expected: list[int]) -> None:
    assert acs_override_lines(source) == expected


def test_no_acs_dependency_is_overridden_outside_acs_tests() -> None:
    found = [
        f"{path.relative_to(TESTS_ROOT)}:{line}"
        for path in _python_files(TESTS_ROOT)
        if not path.is_relative_to(ACS_TESTS)
        for line in acs_override_lines(path.read_text(encoding="utf-8"))
    ]

    assert not found, "ACS dependencies overridden outside tests/codemie_acs:\n" + "\n".join(found)


def test_src_does_not_import_the_test_seam() -> None:
    found = [
        f"{path.relative_to(SRC_ROOT)}:{node.lineno}"
        for path in _python_files(SRC_ROOT)
        if path != SEAM_FILE
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8")))
        if _is_acs_testing_import(node)
    ]

    assert not found, "codemie_acs.testing imported from src:\n" + "\n".join(found)


def test_only_the_seam_module_writes_the_active_seam() -> None:
    found = [
        f"{path.relative_to(SRC_ROOT)}:{node.lineno}"
        for path in _python_files(SRC_ROOT)
        if path != SEAM_FILE
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8")))
        if (isinstance(node, ast.Attribute) and node.attr == "active_seam" and isinstance(node.ctx, ast.Store))
    ]

    assert not found, "active_seam written outside codemie_acs.testing:\n" + "\n".join(found)
