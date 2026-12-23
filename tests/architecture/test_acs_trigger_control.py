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
import re
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
CODE_ROOTS = ("src", "scripts", "standalone")
CHECKED_WORDS = re.compile(r"constraints|disable|replica", re.IGNORECASE)
FORMATTED_VALUE = "{}"

FORBIDDEN_PATTERNS = (
    re.compile(r"\bSET\s+CONSTRAINTS\b[^;]*?\bIMMEDIATE\b", re.IGNORECASE),
    re.compile(r"\bDISABLE\s+TRIGGER\b", re.IGNORECASE),
    re.compile(r"\bENABLE\s+REPLICA\b", re.IGNORECASE),
    re.compile(r"\bsession_replication_role\b", re.IGNORECASE),
)
SQL_COMMENT = re.compile(r"/\*.*?\*/|--[^\n]*", re.DOTALL)
DOCSTRING_OWNERS = (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)


def forbidden_trigger_control(text: str) -> list[str]:
    return [match.group(0) for pattern in FORBIDDEN_PATTERNS for match in pattern.finditer(text)]


def docstring_nodes(tree: ast.AST) -> set[int]:
    nodes = set()
    for owner in ast.walk(tree):
        if isinstance(owner, DOCSTRING_OWNERS) and ast.get_docstring(owner, clean=False) is not None:
            nodes.add(id(owner.body[0].value))
    return nodes


def joined_text(node: ast.JoinedStr) -> str:
    return "".join(part.value if isinstance(part, ast.Constant) else FORMATTED_VALUE for part in node.values)


def string_literals(source: str) -> list[str]:
    tree = ast.parse(source)
    skipped = docstring_nodes(tree) | {
        id(part) for node in ast.walk(tree) if isinstance(node, ast.JoinedStr) for part in node.values
    }
    literals = []
    for node in ast.walk(tree):
        if isinstance(node, ast.JoinedStr):
            literals.append(joined_text(node))
        elif isinstance(node, ast.Constant) and isinstance(node.value, str) and id(node) not in skipped:
            literals.append(node.value)
    return literals


def forbidden_in_file(path: Path) -> list[str]:
    text = path.read_text(encoding="utf-8")
    if not CHECKED_WORDS.search(text):
        return []
    if path.suffix == ".sql":
        return forbidden_trigger_control(SQL_COMMENT.sub(" ", text))
    return [found for literal in string_literals(text) for found in forbidden_trigger_control(literal)]


def forbidden_trigger_control_in_sources(root: Path) -> list[str]:
    findings = []
    for path in sorted(p for p in root.rglob("*") if p.suffix in {".py", ".sql"} and p.is_file()):
        findings.extend(f"{path.relative_to(root).as_posix()}: {found}" for found in forbidden_in_file(path))
    return findings


def forbidden_trigger_control_in_repository(repo_root: Path) -> list[str]:
    return [
        f"{root}/{finding}" for root in CODE_ROOTS for finding in forbidden_trigger_control_in_sources(repo_root / root)
    ]


def test_forbidden_statement_in_a_string_literal_is_reported(tmp_path: Path) -> None:
    package = tmp_path / "package"
    package.mkdir()
    (package / "module.py").write_text(
        "\n".join(
            [
                "def run(session, table):",
                '    session.execute(text("SET CONSTRAINTS ALL IMMEDIATE"))',
                '    session.execute(text(f"ALTER TABLE {table} disable trigger ALL"))',
                '    session.execute(text("ALTER TABLE t ENABLE REPLICA TRIGGER x"))',
                "    session.execute(text(\"SET session_replication_role = 'replica'\"))",
                '    session.execute(text(f"SET CONSTRAINTS {table} IMMEDIATE"))',
                "",
            ]
        ),
        encoding="utf-8",
    )

    findings = forbidden_trigger_control_in_sources(tmp_path)

    assert sorted(findings) == [
        "package/module.py: ENABLE REPLICA",
        "package/module.py: SET CONSTRAINTS ALL IMMEDIATE",
        "package/module.py: SET CONSTRAINTS {} IMMEDIATE",
        "package/module.py: disable trigger",
        "package/module.py: session_replication_role",
    ]


def test_only_an_executed_forbidden_statement_in_a_sql_file_is_reported(tmp_path: Path) -> None:
    package = tmp_path / "package"
    package.mkdir()
    (package / "010_change.sql").write_text(
        "\n".join(
            [
                "-- ALTER TABLE t ENABLE REPLICA TRIGGER x;",
                "/* SET session_replication_role = replica;",
                "   SET CONSTRAINTS ALL IMMEDIATE; */",
                "ALTER TABLE @@SCHEMA@@.acs_grant DISABLE TRIGGER USER;",
                "SET CONSTRAINTS acs_fk IMMEDIATE;",
                "",
            ]
        ),
        encoding="utf-8",
    )

    assert sorted(forbidden_trigger_control_in_sources(tmp_path)) == [
        "package/010_change.sql: DISABLE TRIGGER",
        "package/010_change.sql: SET CONSTRAINTS acs_fk IMMEDIATE",
    ]


def test_repository_code_has_no_trigger_control_statement() -> None:
    assert [root for root in CODE_ROOTS if not (REPO_ROOT / root).is_dir()] == []
    assert forbidden_trigger_control_in_repository(REPO_ROOT) == []
