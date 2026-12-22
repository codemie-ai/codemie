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

"""Architecture guard: system contexts are opened only by the modules the registry lists."""

from __future__ import annotations

import ast
from dataclasses import dataclass
from pathlib import Path

import pytest

from codemie_acs.service.registry import system_authority
from codemie_acs.service.registry.shipped import SHIPPED_REGISTRY

SRC_ROOT = Path(__file__).resolve().parents[2] / "src"
FUNCTION_NAME = "system_context"
DEFINITION_MODULE = "codemie_acs/service/system_context.py"
API_MODULE = "codemie_acs/api.py"
SYNC_MODULE = "codemie_acs/service/registry/sync.py"
SUBJECT_CLASS = "Subject"
SUBJECT_TYPE_ARGUMENT = "type"
SUBJECT_TYPE_POSITION = 1
SYSTEM_SUBJECT_TYPE = "SubjectType.SYSTEM"
SUBJECT_TYPE_CLASS = "SubjectType"
ALLOWED_SUBJECT_TYPES = ("SubjectType.USER", "SubjectType.ANONYMOUS")
ALIAS_CHECKED_NAMES = frozenset({SUBJECT_CLASS, SUBJECT_TYPE_CLASS})
REPLACE_FUNCTION = "replace"
LABEL_ARGUMENT = "label"
OTHER_MODULE = "codemie_acs/service/other.py"
IMPORT_LINE = "from codemie_acs.service.system_context import system_context\n"
SUBJECT_IMPORT = "from codemie_acs.service.context import Subject, SubjectType\n"


@dataclass(frozen=True)
class Violation:
    path: str
    line: int
    rule: str
    detail: str

    def __str__(self) -> str:
        return f"{self.path}:{self.line}: [{self.rule}] {self.detail}"


def _call_name(node: ast.Call) -> str | None:
    func = node.func
    return func.id if isinstance(func, ast.Name) else func.attr if isinstance(func, ast.Attribute) else None


def _label_argument(node: ast.Call) -> ast.expr | None:
    if node.args:
        return node.args[0]
    return next((k.value for k in node.keywords if k.arg == LABEL_ARGUMENT), None)


def _literal_label(node: ast.expr | None) -> str | None:
    return node.value if isinstance(node, ast.Constant) and isinstance(node.value, str) else None


def _is_allowed_type(node: ast.expr | None) -> bool:
    if not isinstance(node, ast.Attribute):
        return False
    name = ast.unparse(node)
    return any(name == allowed or name.endswith(f".{allowed}") for allowed in ALLOWED_SUBJECT_TYPES)


def _mentions_subject_type(node: ast.expr) -> bool:
    return any(
        (isinstance(part, ast.Name) and part.id == SUBJECT_TYPE_CLASS)
        or (isinstance(part, ast.Attribute) and part.attr == SUBJECT_TYPE_CLASS)
        for part in ast.walk(node)
    )


def _type_keyword(node: ast.Call) -> ast.expr | None:
    return next((k.value for k in node.keywords if k.arg == SUBJECT_TYPE_ARGUMENT), None)


def _subject_type_argument(node: ast.Call) -> ast.expr | None:
    if any(isinstance(arg, ast.Starred) for arg in node.args[: SUBJECT_TYPE_POSITION + 1]):
        return None
    if len(node.args) > SUBJECT_TYPE_POSITION:
        return node.args[SUBJECT_TYPE_POSITION]
    return _type_keyword(node)


def _may_build_system_subject(node: ast.Call) -> bool:
    name = _call_name(node)
    if name == SUBJECT_CLASS:
        return not _is_allowed_type(_subject_type_argument(node))
    if name == REPLACE_FUNCTION:
        value = _type_keyword(node)
        return value is not None and _mentions_subject_type(value) and not _is_allowed_type(value)
    return False


def _call_violations(rel_path: str, node: ast.Call) -> list[Violation]:
    label = _literal_label(_label_argument(node))
    if label is None:
        return [Violation(rel_path, node.lineno, "system-context-label", "the label must be a string literal")]
    entry = system_authority(label)
    if entry is None:
        return [Violation(rel_path, node.lineno, "system-context-label", f"label {label!r} is not registered")]
    if rel_path not in entry.modules:
        return [Violation(rel_path, node.lineno, "system-context-module", f"module is not listed for {label!r}")]
    return []


def _alias_violations(rel_path: str, tree: ast.Module) -> list[Violation]:
    return [
        Violation(rel_path, node.lineno, "system-context-alias", "system_context is imported under another name")
        for node in ast.walk(tree)
        if isinstance(node, ast.ImportFrom)
        for alias in node.names
        if alias.name == FUNCTION_NAME and alias.asname not in (None, FUNCTION_NAME)
    ]


def _is_reference(node: ast.AST) -> bool:
    return (isinstance(node, ast.Name) and node.id == FUNCTION_NAME) or (
        isinstance(node, ast.Attribute) and node.attr == FUNCTION_NAME
    )


def _usage_violations(rel_path: str, tree: ast.Module) -> list[Violation]:
    called = {id(node.func) for node in ast.walk(tree) if isinstance(node, ast.Call)}
    found: list[Violation] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Call) and _call_name(node) == FUNCTION_NAME:
            found.extend(_call_violations(rel_path, node))
        elif _is_reference(node) and id(node) not in called:
            found.append(Violation(rel_path, node.lineno, "system-context-reference", "used other than by calling it"))
    return found


def _subject_violations(rel_path: str, tree: ast.Module) -> list[Violation]:
    if rel_path == DEFINITION_MODULE:
        return []
    return [
        Violation(rel_path, node.lineno, "system-subject", "a system subject is built outside system_context")
        for node in ast.walk(tree)
        if isinstance(node, ast.Call) and _may_build_system_subject(node)
    ]


def _subject_alias_violations(rel_path: str, tree: ast.Module) -> list[Violation]:
    return [
        Violation(rel_path, node.lineno, "system-subject-alias", f"{alias.name} is imported under another name")
        for node in ast.walk(tree)
        if isinstance(node, ast.ImportFrom)
        for alias in node.names
        if alias.name in ALIAS_CHECKED_NAMES and alias.asname not in (None, alias.name)
    ]


def check_module(rel_path: str, source: str) -> list[Violation]:
    tree = ast.parse(source, filename=rel_path)
    return [
        *_alias_violations(rel_path, tree),
        *_usage_violations(rel_path, tree),
        *_subject_violations(rel_path, tree),
        *_subject_alias_violations(rel_path, tree),
    ]


def _listed_module_violations(src_root: Path) -> list[Violation]:
    return [
        Violation(module, 0, "system-authority-module", f"listed for {entry.label!r} but not found")
        for entry in SHIPPED_REGISTRY.system_authorities
        for module in entry.modules
        if not (src_root / module).is_file()
    ]


def check_src(src_root: Path) -> None:
    violations: list[Violation] = _listed_module_violations(src_root)
    scanned = 0
    for path in sorted(src_root.rglob("*.py")):
        scanned += 1
        violations.extend(check_module(path.relative_to(src_root).as_posix(), path.read_text(encoding="utf-8")))
    assert scanned, f"no modules scanned under {src_root}"
    assert not violations, "system context violations:\n" + "\n".join(str(v) for v in violations)


def _write(root: Path, rel_path: str, source: str = "") -> None:
    path = root / rel_path
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(source, encoding="utf-8")


@pytest.mark.parametrize(
    "rel_path,source,rule",
    [
        (OTHER_MODULE, IMPORT_LINE + 'with system_context("registry-sync"):\n    pass\n', "system-context-module"),
        (
            OTHER_MODULE,
            "from codemie_acs import api\nwith api.system_context('registry-sync'):\n    pass\n",
            "system-context-module",
        ),
        (SYNC_MODULE, IMPORT_LINE + 'with system_context("unknown-label"):\n    pass\n', "system-context-label"),
        (SYNC_MODULE, IMPORT_LINE + "with system_context(LABEL):\n    pass\n", "system-context-label"),
        (SYNC_MODULE, IMPORT_LINE + 'with system_context(f"{name}"):\n    pass\n', "system-context-label"),
        (SYNC_MODULE, IMPORT_LINE + "with system_context():\n    pass\n", "system-context-label"),
        (
            SYNC_MODULE,
            "from codemie_acs.service.system_context import system_context as open_system\n",
            "system-context-alias",
        ),
        (SYNC_MODULE, IMPORT_LINE + "opener = system_context\n", "system-context-reference"),
        (SYNC_MODULE, "from codemie_acs import api\nopener = api.system_context\n", "system-context-reference"),
        (SYNC_MODULE, IMPORT_LINE + "run(system_context)\n", "system-context-reference"),
        (
            OTHER_MODULE,
            "from codemie_acs.service.context import Subject, SubjectType\n"
            "subject = Subject('x', SubjectType.SYSTEM, None)\n",
            "system-subject",
        ),
        (
            OTHER_MODULE,
            "from codemie_acs.service.context import Subject, SubjectType\n"
            "subject = Subject('x', type=SubjectType.SYSTEM)\n",
            "system-subject",
        ),
        (
            OTHER_MODULE,
            "from codemie_acs.service import context\nsubject = context.Subject(id='x', type=context.SubjectType.SYSTEM)\n",
            "system-subject",
        ),
        (
            SYNC_MODULE,
            "from codemie_acs.service.context import Subject, SubjectType\n"
            "subject = Subject('x', SubjectType.SYSTEM, None)\n",
            "system-subject",
        ),
        (OTHER_MODULE, SUBJECT_IMPORT + "subject = Subject('x', SubjectType('system'))\n", "system-subject"),
        (OTHER_MODULE, SUBJECT_IMPORT + "subject = Subject('x', SubjectType['SYSTEM'])\n", "system-subject"),
        (OTHER_MODULE, SUBJECT_IMPORT + "subject = Subject('x', kind)\n", "system-subject"),
        (OTHER_MODULE, SUBJECT_IMPORT + "subject = Subject(id='x', type=kind)\n", "system-subject"),
        (OTHER_MODULE, SUBJECT_IMPORT + "subject = Subject(**fields)\n", "system-subject"),
        (OTHER_MODULE, SUBJECT_IMPORT + "subject = Subject(*fields)\n", "system-subject"),
        (OTHER_MODULE, SUBJECT_IMPORT + "subject = Subject('x')\n", "system-subject"),
        (
            OTHER_MODULE,
            SUBJECT_IMPORT + "from dataclasses import replace\nsubject = replace(user, type=SubjectType.SYSTEM)\n",
            "system-subject",
        ),
        (
            OTHER_MODULE,
            SUBJECT_IMPORT + "import dataclasses\nsubject = dataclasses.replace(user, type=SubjectType('system'))\n",
            "system-subject",
        ),
        (
            OTHER_MODULE,
            "from codemie_acs.service.context import Subject as Who\n",
            "system-subject-alias",
        ),
        (
            OTHER_MODULE,
            "from codemie_acs.vocabulary import SubjectType as Kind\n",
            "system-subject-alias",
        ),
    ],
)
def test_forbidden(rel_path: str, source: str, rule: str) -> None:
    assert rule in {v.rule for v in check_module(rel_path, source)}


@pytest.mark.parametrize(
    "rel_path,source",
    [
        (SYNC_MODULE, IMPORT_LINE + 'with system_context("registry-sync"):\n    pass\n'),
        (
            SYNC_MODULE,
            'from codemie_acs import api\nwith api.system_context("registry-sync"):\n    pass\n',
        ),
        (SYNC_MODULE, IMPORT_LINE + 'with system_context(label="registry-sync"):\n    pass\n'),
        (SYNC_MODULE, "from codemie_acs.service.system_context import system_context as system_context\n"),
        (API_MODULE, IMPORT_LINE + '__all__ = ["system_context"]\n'),
        (
            OTHER_MODULE,
            "from codemie_acs.service.context import Subject, SubjectType\n"
            "subject = Subject('x', SubjectType.USER, user)\nanonymous = Subject('x', type=SubjectType.ANONYMOUS)\n",
        ),
        (
            OTHER_MODULE,
            "from codemie_acs.service import context\n"
            "subject = context.Subject(id='x', type=context.SubjectType.ANONYMOUS)\n",
        ),
        (
            OTHER_MODULE,
            SUBJECT_IMPORT + "from dataclasses import replace\nsubject = replace(user, type=SubjectType.USER)\n",
        ),
        (OTHER_MODULE, "from dataclasses import replace\nline = replace(permission, type=target_type)\n"),
        (OTHER_MODULE, "from codemie_acs.service.context import Subject as Subject\n"),
    ],
)
def test_allowed(rel_path: str, source: str) -> None:
    assert check_module(rel_path, source) == []


def test_the_definition_builds_its_system_subject() -> None:
    source = (SRC_ROOT / DEFINITION_MODULE).read_text(encoding="utf-8")

    assert SYSTEM_SUBJECT_TYPE in source
    assert check_module(DEFINITION_MODULE, source) == []


def test_the_api_reexport_passes() -> None:
    source = (SRC_ROOT / API_MODULE).read_text(encoding="utf-8")

    assert FUNCTION_NAME in source
    assert check_module(API_MODULE, source) == []


def test_the_registry_lists_the_sync_module_for_its_label() -> None:
    entry = system_authority("registry-sync")

    assert entry is not None
    assert SYNC_MODULE in entry.modules


def test_real_src_tree_opens_system_contexts_only_where_listed() -> None:
    check_src(SRC_ROOT)


def test_tree_violation_is_reported(tmp_path: Path) -> None:
    _write(tmp_path, OTHER_MODULE, IMPORT_LINE + 'system_context("registry-sync")\n')

    with pytest.raises(AssertionError) as error:
        check_src(tmp_path)

    assert f"{OTHER_MODULE}:2" in str(error.value)


def test_tree_missing_a_listed_module_is_reported(tmp_path: Path) -> None:
    _write(tmp_path, OTHER_MODULE)

    with pytest.raises(AssertionError) as error:
        check_src(tmp_path)

    assert f"{SYNC_MODULE}:0: [system-authority-module]" in str(error.value)


def test_tree_without_modules_fails(tmp_path: Path) -> None:
    with pytest.raises(AssertionError):
        check_src(tmp_path)
