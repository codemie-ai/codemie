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
from collections.abc import Iterable
from functools import cache
from pathlib import Path

import pytest

from codemie_acs import api as acs_api
from codemie_acs.api import Authorized, Gate, Visible

TESTS_ROOT = Path(__file__).resolve().parents[1]
REPO_ROOT = TESTS_ROOT.parent
SRC_ROOT = REPO_ROOT / "src"
ACS_TESTS = TESTS_ROOT / "codemie_acs"
FORM_CLASSES = frozenset({Authorized.__name__, Visible.__name__, Gate.__name__})
SEAM_MODULE = "codemie_acs.testing"
REEXPORT_MODULE = acs_api.__name__
IMPORT_FUNCTIONS = frozenset({"import_module", "__import__"})
SEAM_FILE = SRC_ROOT / "codemie_acs" / "testing.py"
ACS_PACKAGE = "codemie_acs"
STARTUP_MODULE = "codemie_acs.bootstrap"
STARTUP_STEP = f"{STARTUP_MODULE}.run_startup_steps"
PATCH_CALLS = frozenset({"patch", "patch.object", "monkeypatch.setattr", "mocker.patch", "mocker.patch.object"})
PATCH_SUFFIXES = (".patch", ".patch.object")


def _name(node: ast.AST) -> str | None:
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute):
        return node.attr
    return None


def _is_form(node: ast.AST) -> bool:
    return isinstance(node, ast.Call) and _name(node.func) in FORM_CLASSES


def _python_files(root: Path) -> list[Path]:
    return sorted(p for p in root.rglob("*.py") if "__pycache__" not in p.parts)


@cache
def _read(path: Path) -> str:
    return path.read_text(encoding="utf-8")


@cache
def _parse(source: str) -> ast.Module:
    return ast.parse(source)


def _bound_form_names(nodes: Iterable[ast.AST]) -> frozenset[str]:
    names: set[str] = set()
    for node in nodes:
        if isinstance(node, ast.Assign | ast.AnnAssign) and _is_form(node.value):
            targets = node.targets if isinstance(node, ast.Assign) else [node.target]
            names.update(name for name in map(_name, targets) if name)
    return frozenset(names)


@cache
def acs_dependencies() -> frozenset[str]:
    return frozenset().union(*(_bound_form_names(ast.walk(_parse(_read(path)))) for path in _python_files(SRC_ROOT)))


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


def form_override_lines(source: str) -> list[int]:
    tree = _parse(source)
    bound = acs_dependencies() | _bound_form_names(ast.walk(tree))
    return [key.lineno for key in _override_keys(tree) if _is_form(key) or _name(key) in bound]


def _under_seam(module: str) -> bool:
    return module == SEAM_MODULE or module.startswith(SEAM_MODULE + ".")


def _from_base(node: ast.ImportFrom, module: str, is_package: bool) -> str:
    if not node.level:
        return node.module or ""
    package = module if is_package else module.rpartition(".")[0]
    parts = package.split(".")
    base = ".".join(parts[: max(len(parts) - (node.level - 1), 0)])
    return f"{base}.{node.module}" if node.module else base


def _imported_modules(node: ast.AST, module: str, is_package: bool) -> list[str]:
    if isinstance(node, ast.Import):
        return [alias.name for alias in node.names]
    if isinstance(node, ast.ImportFrom):
        base = _from_base(node, module, is_package)
        return [base, *(f"{base}.{alias.name}" for alias in node.names)]
    if isinstance(node, ast.Call) and _name(node.func) in IMPORT_FUNCTIONS and node.args:
        first = node.args[0]
        if isinstance(first, ast.Constant) and isinstance(first.value, str):
            return [first.value]
    return []


def seam_import_lines(source: str, module: str, is_package: bool = False) -> list[int]:
    return [
        node.lineno
        for node in ast.walk(_parse(source))
        if any(_under_seam(target) for target in _imported_modules(node, module, is_package))
    ]


def active_seam_store_lines(source: str) -> list[int]:
    return [
        node.lineno
        for node in ast.walk(_parse(source))
        if isinstance(node, ast.Attribute) and node.attr == "active_seam" and isinstance(node.ctx, ast.Store)
    ]


def _dotted(node: ast.AST) -> str | None:
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute):
        base = _dotted(node.value)
        return f"{base}.{node.attr}" if base else None
    return None


def _import_bindings(tree: ast.AST) -> dict[str, set[str]]:
    bindings: dict[str, set[str]] = {}
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                if alias.asname:
                    bindings.setdefault(alias.asname, set()).add(alias.name)
                else:
                    root = alias.name.split(".")[0]
                    bindings.setdefault(root, set()).add(root)
        elif isinstance(node, ast.ImportFrom) and not node.level and node.module:
            for alias in node.names:
                bindings.setdefault(alias.asname or alias.name, set()).add(f"{node.module}.{alias.name}")
    return bindings


def _resolved(dotted: str, bindings: dict[str, set[str]]) -> set[str]:
    head, _, rest = dotted.partition(".")
    return {f"{origin}.{rest}" if rest else origin for origin in bindings.get(head, {head})}


def _within(path: str, root: str) -> bool:
    return path == root or path.startswith(root + ".")


def _is_acs_internal(path: str) -> bool:
    return _within(path, ACS_PACKAGE) and not _within(path, SEAM_MODULE) and not _within(path, STARTUP_STEP)


def _through_reexport(path: str) -> str:
    prefix = REEXPORT_MODULE + "."
    if not path.startswith(prefix):
        return path
    name, _, rest = path.removeprefix(prefix).partition(".")
    origin = getattr(getattr(acs_api, name, None), "__module__", None)
    if not isinstance(origin, str) or origin == REEXPORT_MODULE:
        return path
    return f"{origin}.{name}.{rest}" if rest else f"{origin}.{name}"


def _owner_through_reexport(path: str) -> str:
    owner, _, attribute = path.rpartition(".")
    return f"{_through_reexport(owner)}.{attribute}" if owner else path


def _is_patch_call(node: ast.Call, bindings: dict[str, set[str]]) -> bool:
    dotted = _dotted(node.func)
    if dotted is None:
        return False
    candidates = {dotted, *_resolved(dotted, bindings)}
    return any(c in PATCH_CALLS or c.endswith(PATCH_SUFFIXES) for c in candidates)


def _patch_target(node: ast.Call) -> ast.AST | None:
    if node.args:
        return node.args[0]
    return next((kw.value for kw in node.keywords if kw.arg == "target"), None)


def _string_constants(tree: ast.AST) -> dict[str, str]:
    constants: dict[str, str] = {}
    for node in ast.walk(tree):
        if isinstance(node, ast.Assign) and isinstance(node.value, ast.Constant) and isinstance(node.value.value, str):
            constants.update({target.id: node.value.value for target in node.targets if isinstance(target, ast.Name)})
    return constants


def _joined_prefix(node: ast.JoinedStr, constants: dict[str, str]) -> str:
    text = ""
    for part in node.values:
        if isinstance(part, ast.Constant) and isinstance(part.value, str):
            text += part.value
        elif isinstance(part, ast.FormattedValue) and isinstance(part.value, ast.Name) and part.value.id in constants:
            text += constants[part.value.id]
        else:
            break
    return text


def _static_prefix(node: ast.AST, constants: dict[str, str]) -> str | None:
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value
    if isinstance(node, ast.Name) and node.id in constants:
        return constants[node.id]
    if isinstance(node, ast.JoinedStr):
        return _joined_prefix(node, constants)
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
        return _static_prefix(node.left, constants)
    return None


def _is_whole_string(node: ast.AST, constants: dict[str, str]) -> bool:
    return (isinstance(node, ast.Constant) and isinstance(node.value, str)) or (
        isinstance(node, ast.Name) and node.id in constants
    )


def _may_start_in_acs_internals(text: str) -> bool:
    return _is_acs_internal(text.rstrip(".")) or ACS_PACKAGE.startswith(text)


def _patched_attribute(node: ast.Call, constants: dict[str, str]) -> str | None:
    if len(node.args) > 1:
        return _static_prefix(node.args[1], constants)
    return next((_static_prefix(kw.value, constants) for kw in node.keywords if kw.arg in {"attribute", "name"}), None)


def _targets_acs_internals(
    target: ast.AST, bindings: dict[str, set[str]], constants: dict[str, str], attribute: str | None = None
) -> bool:
    text = _static_prefix(target, constants)
    if text is not None:
        if _is_whole_string(target, constants):
            return _is_acs_internal(_owner_through_reexport(text))
        return bool(text) and _may_start_in_acs_internals(text)
    dotted = _dotted(target)
    if dotted is None:
        return False
    return any(
        _is_acs_internal(_attributed(_through_reexport(path), attribute)) for path in _resolved(dotted, bindings)
    )


def _attributed(path: str, attribute: str | None) -> str:
    return f"{path}.{attribute}" if path == STARTUP_MODULE and attribute is not None else path


def acs_patch_lines(source: str) -> list[int]:
    tree = _parse(source)
    bindings = _import_bindings(tree)
    constants = _string_constants(tree)
    lines: list[int] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Call) and _is_patch_call(node, bindings):
            target = _patch_target(node)
            if target is not None and _targets_acs_internals(
                target, bindings, constants, _patched_attribute(node, constants)
            ):
                lines.append(node.lineno)
    return sorted(lines)


def _module_of(path: Path) -> tuple[str, bool]:
    parts = path.relative_to(SRC_ROOT).with_suffix("").parts
    return (".".join(parts[:-1]), True) if parts[-1] == "__init__" else (".".join(parts), False)


def _store_scope() -> list[Path]:
    return [*(p for p in _python_files(SRC_ROOT) if p != SEAM_FILE), *_python_files(TESTS_ROOT)]


@pytest.mark.parametrize(
    "source,expected",
    [
        ('patch("codemie_acs.service.facade.active_seam")\n', [1]),
        ('mock.patch("codemie_acs.service.facade.active_seam")\n', [1]),
        ('patch.object(facade, "active_seam")\nfrom codemie_acs.service import facade\n', [1]),
        ('monkeypatch.setattr("codemie_acs.service.facade.active_seam", x)\n', [1]),
        ('from codemie_acs.service import facade\nmonkeypatch.setattr(facade, "active_seam", x)\n', [2]),
        ('mocker.patch("codemie_acs.legacy.adapter.LegacyAdapter")\n', [1]),
        ('from codemie_acs.legacy import adapter\nmocker.patch.object(adapter, "LegacyAdapter")\n', [2]),
        ('@patch("codemie_acs.repository.mode.read_mode")\ndef test_x(m):\n    pass\n', [1]),
        ('@patch.object(facade, "x")\ndef test_x(m):\n    pass\nfrom codemie_acs.service import facade\n', [1]),
        ('patch(target="codemie_acs.service.facade.x")\n', [1]),
        ('from codemie_acs.service import facade\npatch.object(target=facade, attribute="x")\n', [2]),
        ('with patch("codemie_acs.service.native.NativeImplementation"):\n    pass\n', [1]),
        ('patch("codemie_acs.legacy.checks.run")\n', [1]),
        ('patch("codemie_acs.repository.registry.load")\n', [1]),
        ('patch("codemie_acs.rest_api.security.acs_error_handler")\n', [1]),
        ('patch("codemie_acs.service")\n', [1]),
        ('patch("codemie_acs.rest_api.security")\n', [1]),
        ('patch("codemie_acs.service_helpers.x")\n', [1]),
        ('patch("codemie_acs.rest_api.schemas.AcsMode")\n', [1]),
        ('patch("codemie_acs.rest_api.routers.assistants.x")\n', [1]),
        ('patch("codemie_acs.rest_api.security_extra.x")\n', [1]),
        ('patch("codemie_acs")\n', [1]),
        ('patch("codemie_acs_other.x")\n', []),
        ('from codemie_acs.service.facade import NativeImplementation\npatch.object(NativeImplementation, "x")\n', [2]),
        ('from codemie_acs.service.facade import NativeImplementation as Impl\npatch.object(Impl, "x")\n', [2]),
        ('from codemie_acs.service import facade as acs_facade\npatch.object(acs_facade, "x")\n', [2]),
        ('import codemie_acs.service.facade as acs_facade\npatch.object(acs_facade, "x")\n', [2]),
        ('import codemie_acs.service.facade\npatch.object(codemie_acs.service.facade, "x")\n', [2]),
        (
            'import codemie_acs.service.facade\npatch.object(codemie_acs.service.facade.NativeImplementation, "x")\n',
            [2],
        ),
        ('from codemie_acs.service import facade\npatch.object(facade.NativeImplementation, "x")\n', [2]),
        ('from codemie_acs import service\npatch.object(service.facade.NativeImplementation, "x")\n', [2]),
        ('from codemie_acs import service as svc\nmonkeypatch.setattr(svc.facade, "x", y)\n', [2]),
        ('from codemie_acs.service import facade\nmonkeypatch.setattr(facade.NativeImplementation, "x", y)\n', [2]),
        ('from unittest.mock import patch as p\nfrom codemie_acs.service import facade\np.object(facade, "x")\n', [3]),
        ('from codemie_acs.testing import acs_seam\npatch.object(acs_seam, "x")\n', []),
        ('patch("codemie_acs.testing.acs_seam")\n', []),
        ('patch("codemie_acs.api.authorize")\n', [1]),
        ('from codemie_acs.api import Authorized\npatch.object(Authorized, "__call__", x)\n', [2]),
        ('from codemie_acs.api import Gate\nmonkeypatch.setattr(Gate, "__call__", x)\n', [2]),
        ('patch("codemie_acs.api.Gate.__call__")\n', [1]),
        ('from codemie_acs import api\npatch.object(api.Visible, "__call__", x)\n', [2]),
        ('patch("codemie_acs.bootstrap.run_startup_steps")\n', []),
        ('from codemie_acs import bootstrap\npatch.object(bootstrap, "run_startup_steps")\n', []),
        ('patch("codemie_acs.bootstrap.other_step")\n', [1]),
        ('from codemie_acs import bootstrap\npatch.object(bootstrap, "other_step")\n', [2]),
        ('from codemie_acs import bootstrap\nmonkeypatch.setattr(bootstrap, "other_step", x)\n', [2]),
        ('patch("codemie_acs.testing.acs_seam.x")\n', []),
        ('from codemie_acs import api\nmonkeypatch.setattr(api, "authorize", x)\n', [2]),
        ('from codemie_acs import testing\npatch.object(testing, "x")\n', []),
        ('patch("codemie.rest_api.main.bootstrap.run_startup_steps")\n', []),
        ('patch("codemie.service.assistant.facade")\n', []),
        ('from codemie.service import facade\npatch.object(facade, "x")\n', []),
        ('patch.object(self.facade, "x")\n', []),
        ('patch.dict(config, {})\nsetattr(facade, "x", y)\n', []),
        ('from codemie_acs.service import facade\nvalue = facade.NativeImplementation\n', []),
        ('patch(f"codemie_acs.service.{name}")\n', [1]),
        ('patch("codemie_acs.service." + name)\n', [1]),
        ('TARGET = "codemie_acs.service.facade.x"\npatch(TARGET)\n', [2]),
        ('TARGET = "codemie_acs.service.facade"\npatch.object(TARGET, "x")\n', [2]),
        ('PKG = "codemie_acs.service"\npatch(f"{PKG}.facade.x")\n', [2]),
        ('PKG = "codemie_acs.service"\npatch(PKG + ".facade.x")\n', [2]),
        ('PKG = "codemie.service"\npatch(f"{PKG}.facade.x")\n', []),
        ('patch(f"{module}.x")\n', []),
        ('patch(build_target())\n', []),
        ('patch(f"codemie.service.{name}")\n', []),
        ('patch("codemie.service." + name)\n', []),
        ('TARGET = "codemie.rest_api.main.x"\npatch(TARGET)\n', []),
        ('patch.dict(config, {})\n', []),
    ],
)
def test_patch_check_finds_acs_internals(source: str, expected: list[int]) -> None:
    assert acs_patch_lines(source) == expected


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
        ('app.dependency_overrides[Gate("assistant.read", denied)] = x\n', [1]),
        ('app.dependency_overrides[security.Gate("assistant.read")] = x\n', [1]),
        ('gate = Gate("assistant.read")\napp.dependency_overrides[gate] = x\n', [2]),
        ('read = Authorized(A, "assistant.read", nf, d)\napp.dependency_overrides.pop(read)\n', [2]),
        ('def test_x():\n    gate = Gate("assistant.read")\n    app.dependency_overrides[gate] = x\n', [3]),
        ('def test_x():\n    gate: Gate = Gate("assistant.read")\n    app.dependency_overrides.pop(gate)\n', [3]),
        ('def test_x():\n    other = make("assistant.read")\n    app.dependency_overrides[other] = x\n', []),
        ("app.dependency_overrides[authenticate] = x\n", []),
        ('other = make("assistant.read")\napp.dependency_overrides[other] = x\n', []),
    ],
)
def test_detector_finds_acs_override_keys(source: str, expected: list[int]) -> None:
    assert form_override_lines(source) == expected


@pytest.mark.parametrize(
    "source,module,is_package,expected",
    [
        ("import codemie_acs.testing\n", "codemie.service.assistant", False, [1]),
        ("import codemie_acs.testing as seam\n", "codemie.service.assistant", False, [1]),
        ("from codemie_acs import testing\n", "codemie.service.assistant", False, [1]),
        ("from codemie_acs.testing import acs_seam\n", "codemie.service.assistant", False, [1]),
        ("from . import testing\n", "codemie_acs.service_helpers", False, [1]),
        ("from .testing import acs_seam\n", "codemie_acs.service_helpers", False, [1]),
        ("from .. import testing\n", "codemie_acs.service.facade", False, [1]),
        ("from ..testing import acs_seam\n", "codemie_acs.service.facade", False, [1]),
        ("from . import testing\n", "codemie_acs", True, [1]),
        ("from .testing import acs_seam\n", "codemie_acs", True, [1]),
        ("from . import testing\n", "codemie_acs.service", True, []),
        ("from codemie_acs import api\n", "codemie.service.assistant", False, []),
        ("from codemie_acs.api import Authorized\n", "codemie.service.assistant", False, []),
        ("from . import testing\n", "codemie.service.assistant", False, []),
        ("from . import api\n", "codemie_acs.service_helpers", False, []),
        ('import importlib\nimportlib.import_module("codemie_acs.testing")\n', "codemie.service.assistant", False, [2]),
        ('__import__("codemie_acs.testing")\n', "codemie.service.assistant", False, [1]),
        ('importlib.import_module("codemie_acs.api")\n', "codemie.service.assistant", False, []),
    ],
)
def test_import_check_finds_the_seam_module(source: str, module: str, is_package: bool, expected: list[int]) -> None:
    assert seam_import_lines(source, module, is_package) == expected


@pytest.mark.parametrize(
    "source,expected",
    [
        ("facade.active_seam = x\n", [1]),
        ("service.facade.active_seam = seam\n", [1]),
        ("facade.active_seam: Seam | None = x\n", [1]),
        ("value = facade.active_seam\n", []),
        ("assert facade.active_seam is before\n", []),
    ],
)
def test_store_check_finds_writes_of_the_active_seam(source: str, expected: list[int]) -> None:
    assert active_seam_store_lines(source) == expected


def test_store_check_scans_src_outside_the_seam_module_and_all_tests() -> None:
    scope = set(_store_scope())

    assert SEAM_FILE not in scope
    assert SRC_ROOT / "codemie_acs" / "service" / "facade.py" in scope
    assert Path(__file__).resolve() in scope


def test_no_acs_dependency_is_overridden_outside_acs_tests() -> None:
    found = [
        f"{path.relative_to(TESTS_ROOT)}:{line}"
        for path in _python_files(TESTS_ROOT)
        if not path.is_relative_to(ACS_TESTS)
        for line in form_override_lines(_read(path))
    ]

    assert not found, "ACS dependencies overridden outside tests/codemie_acs:\n" + "\n".join(found)


def test_src_does_not_import_the_test_seam() -> None:
    found = [
        f"{path.relative_to(SRC_ROOT)}:{line}"
        for path in _python_files(SRC_ROOT)
        if path != SEAM_FILE
        for line in seam_import_lines(_read(path), *_module_of(path))
    ]

    assert not found, "codemie_acs.testing imported from src:\n" + "\n".join(found)


def test_only_the_seam_module_writes_the_active_seam() -> None:
    found = [
        f"{path.relative_to(REPO_ROOT)}:{line}"
        for path in _store_scope()
        for line in active_seam_store_lines(_read(path))
    ]

    assert not found, "active_seam written outside codemie_acs.testing:\n" + "\n".join(found)


def test_no_acs_patch_outside_acs_tests() -> None:
    found = [
        f"{path.relative_to(TESTS_ROOT)}:{line}"
        for path in _python_files(TESTS_ROOT)
        if not path.is_relative_to(ACS_TESTS)
        for line in acs_patch_lines(_read(path))
    ]

    assert not found, "ACS internals patched outside tests/codemie_acs:\n" + "\n".join(found)
