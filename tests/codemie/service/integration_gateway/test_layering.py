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

"""Core modules never import an adapter, the codeminions service or the credentials package, relative imports included."""

from __future__ import annotations

import ast
from pathlib import Path

import codemie.service.integration_gateway as gateway

_PACKAGE = "codemie.service.integration_gateway"
_FORBIDDEN = (
    f"{_PACKAGE}.adapters",
    "codemie.service.codeminions",
    "codemie.service.integration_credentials",
    "sqlmodel",
    "sqlalchemy",
    "codemie.repository",
    "codemie.clients",
    "codemie.service.integration_audit",
)


def _imported_modules(source: str, package: str) -> list[str]:
    """Absolute names of everything `source` imports; `package` is the module's own package.

    For `from X import a` both `X` and `X.a` are listed, so `from pkg import adapters` is caught too.
    """
    names: list[str] = []
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.Import):
            names += [alias.name for alias in node.names]
        elif isinstance(node, ast.ImportFrom):
            base = node.module or ""
            if node.level:
                anchor = package.split(".")[: len(package.split(".")) - (node.level - 1)]
                base = ".".join([*anchor, *([node.module] if node.module else [])])
            names.append(base)
            names += [f"{base}.{alias.name}" for alias in node.names if alias.name != "*"]
    return names


def _is_forbidden(name: str) -> bool:
    return any(name == bad or name.startswith(bad + ".") for bad in _FORBIDDEN)


def test_resolver_makes_relative_imports_absolute() -> None:
    assert _imported_modules("from .adapters import x", _PACKAGE) == [f"{_PACKAGE}.adapters", f"{_PACKAGE}.adapters.x"]
    assert _imported_modules("from . import adapters", _PACKAGE) == [_PACKAGE, f"{_PACKAGE}.adapters"]
    assert _imported_modules("from ..codeminions import y", _PACKAGE) == [
        "codemie.service.codeminions",
        "codemie.service.codeminions.y",
    ]
    assert _imported_modules("import a.b, c\nfrom d.e import f", _PACKAGE) == ["a.b", "c", "d.e", "d.e.f"]


def test_forbidden_matches_the_name_and_its_children_only() -> None:
    assert _is_forbidden(f"{_PACKAGE}.adapters")
    assert _is_forbidden(f"{_PACKAGE}.adapters.agentx")
    assert _is_forbidden("codemie.service.codeminions.runner")
    assert not _is_forbidden(f"{_PACKAGE}.adapters_other")
    assert not _is_forbidden("codemie.service.codeminionsx")
    assert _is_forbidden("codemie.service.integration_credentials.releaser")


def test_forbidden_includes_database_modules():
    assert _is_forbidden("sqlmodel")
    assert _is_forbidden("sqlalchemy.ext.asyncio")
    assert _is_forbidden("codemie.repository.base")
    assert _is_forbidden("codemie.service.integration_audit.sink")
    assert not _is_forbidden("sqlmodelx")


def test_core_imports_no_adapter_codeminions_or_credentials() -> None:
    root = Path(gateway.__file__).parent
    modules = [p for p in sorted(root.rglob("*.py")) if "adapters" not in p.relative_to(root).parts]
    offenders = []
    for path in modules:
        parts = path.relative_to(root).with_suffix("").parts
        package = ".".join([_PACKAGE, *parts[:-1]])
        offenders += [
            f"{path.relative_to(root)}: {name}"
            for name in _imported_modules(path.read_text(encoding="utf-8"), package)
            if _is_forbidden(name)
        ]

    assert modules
    assert offenders == []


def test_core_imports_no_tools_package() -> None:
    root = Path(gateway.__file__).parent
    modules = [p for p in sorted(root.rglob("*.py")) if "adapters" not in p.relative_to(root).parts]
    offenders = []
    for path in modules:
        parts = path.relative_to(root).with_suffix("").parts
        package = ".".join([_PACKAGE, *parts[:-1]])
        offenders += [
            f"{path.relative_to(root)}: {name}"
            for name in _imported_modules(path.read_text(encoding="utf-8"), package)
            if name == "codemie_tools" or name.startswith("codemie_tools.")
        ]

    assert modules
    assert offenders == []


def test_authz_router_imports_no_adapter() -> None:
    router = root_of_codemie() / "rest_api" / "routers" / "integration_gateway_authz.py"
    names = _imported_modules(router.read_text(encoding="utf-8"), "codemie.rest_api.routers")

    assert names
    assert [name for name in names if name == f"{_PACKAGE}.adapters" or name.startswith(f"{_PACKAGE}.adapters.")] == []


def root_of_codemie() -> Path:
    return Path(gateway.__file__).parents[2]
