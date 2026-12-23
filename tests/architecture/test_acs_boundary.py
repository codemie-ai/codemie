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

"""Architecture guard: the ACS package stays behind its boundary.

Code under ``src/codemie`` may reach ``codemie_acs`` only through ``codemie_acs.api``,
``codemie_acs.context_api`` and ``codemie_acs.bootstrap``. ACS persistence models are imported only by the ACS service and
repository layers. ACS routers live in ``codemie_acs.rest_api``, which talks only to itself and the
service facade, and non-legacy ACS modules depend on a short list of shared ``codemie`` modules.
Outside the ACS package and its migrations, no module holds ``acs_``/``acs.`` names or sets
``acs.*`` session settings. Every rule is checked on the AST of each ``.py`` file under ``src/``,
so the guard needs no database.
"""

from __future__ import annotations

import ast
import re
from dataclasses import dataclass
from pathlib import Path

import pytest

SRC_ROOT = Path(__file__).resolve().parents[2] / "src"
HOST_PACKAGE = "codemie"
ACS_PACKAGE = "codemie_acs"
ACS_MODELS = "codemie_acs.models"
ACS_DATA_OWNERS = ("codemie_acs.service", "codemie_acs.repository")
ACS_LEGACY = "codemie_acs.legacy"
ACS_APIS = ("codemie_acs.api", "codemie_acs.context_api")
ACS_ENTRY_MODULES = (*ACS_APIS, "codemie_acs.bootstrap")
ACS_REPOSITORY = "codemie_acs.repository"
ACS_SERVICE = "codemie_acs.service"
ACS_HTTP_LAYER = "codemie_acs.rest_api"
ACS_ROUTER_TARGETS = (ACS_HTTP_LAYER, ACS_SERVICE)
ROUTER_CLASS = "APIRouter"
SHARED_CODEMIE_MODULES: tuple[str, ...] = (
    "codemie.configs.config",
    "codemie.configs.logger",
    "codemie.clients.postgres",
    "codemie.core.exceptions",
    "codemie.rest_api.security.user",
    "codemie.utils.leader_lock",
    "codemie.service.monitoring.base_monitoring_service",
)
ROUTER_ONLY_CODEMIE_MODULES = ("codemie.rest_api.security.authentication",)
AUTHENTICATION_IMPORTERS = (ACS_HTTP_LAYER, "codemie_acs.testing")
POSTGRES_CLIENT = "codemie/clients/postgres.py"
MIGRATIONS_DIR = "external/alembic/versions/"
ACS_SETTING_OWNERS = (POSTGRES_CLIENT, "codemie_acs/repository/", MIGRATIONS_DIR)
ACS_LITERAL_FREE_ZONES = ("codemie_acs/", MIGRATIONS_DIR)
ACS_LITERAL = re.compile(r"(?<![a-z0-9_])acs[_.]", re.IGNORECASE)
SAML_LITERALS: dict[str, frozenset[str]] = {"codemie/enterprise/mcp_auth/": frozenset({"acs_url="})}
ACS_SETTING_SQL = re.compile(r"set_config\s*\(\s*'acs\.|\bset\s+(?:local\s+|session\s+)?\"?acs\.", re.IGNORECASE)
RUNTIME_SETTING_SQL = re.compile(r"set_config\s*\((?!\s*')", re.IGNORECASE)
DYNAMIC_IMPORT_CALLS = ("import_module", "__import__")


@dataclass(frozen=True)
class Violation:
    path: str
    line: int
    rule: str
    detail: str

    def __str__(self) -> str:
        return f"{self.path}:{self.line}: [{self.rule}] {self.detail}"


def _under(name: str, *prefixes: str) -> bool:
    return any(name == p or name.startswith(p + ".") for p in prefixes)


def _module_name(rel_path: str) -> tuple[str, bool]:
    parts = rel_path.removesuffix(".py").split("/")
    if parts[-1] == "__init__":
        return ".".join(parts[:-1]), True
    return ".".join(parts), False


def _relative_base(package: str, level: int) -> str:
    parts = package.split(".")
    return ".".join(parts[: len(parts) - (level - 1)])


def _resolve_relative(rel_path: str, node: ast.ImportFrom) -> str:
    module, is_package = _module_name(rel_path)
    base = _relative_base(module if is_package else module.rpartition(".")[0], node.level)
    return f"{base}.{node.module}" if node.module else base


def _call_name(node: ast.Call) -> str | None:
    func = node.func
    return func.id if isinstance(func, ast.Name) else func.attr if isinstance(func, ast.Attribute) else None


def _str_value(node: ast.AST | None) -> str | None:
    return node.value if isinstance(node, ast.Constant) and isinstance(node.value, str) else None


def _first_str_arg(node: ast.Call) -> str | None:
    return _str_value(node.args[0] if node.args else None)


def _keyword(node: ast.Call, arg: str) -> ast.expr | None:
    return next((k.value for k in node.keywords if k.arg == arg), None)


def _import_module_target(node: ast.Call) -> str | None:
    name = _str_value(node.args[0] if node.args else _keyword(node, "name"))
    if name is None or _call_name(node) not in DYNAMIC_IMPORT_CALLS:
        return None
    if not name.startswith(".") or _call_name(node) == "__import__":
        return name
    keyword_package = _keyword(node, "package")
    package = _str_value(node.args[1] if len(node.args) > 1 else keyword_package)
    if package is None:
        return None
    level = len(name) - len(name.lstrip("."))
    base = _relative_base(package, level)
    return f"{base}.{name[level:]}" if name[level:] else base


def _imports(rel_path: str, tree: ast.Module) -> list[tuple[str, int]]:
    targets: list[tuple[str, int]] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            targets.extend((alias.name, node.lineno) for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            base = _resolve_relative(rel_path, node) if node.level else node.module or ""
            targets.extend((f"{base}.{alias.name}", node.lineno) for alias in node.names)
        elif isinstance(node, ast.Call):
            target = _import_module_target(node)
            if target:
                targets.append((target, node.lineno))
    return targets


def _package_2_breach(module: str, target: str) -> bool:
    if not _under(module, ACS_PACKAGE) or _under(module, ACS_LEGACY) or not _under(target, HOST_PACKAGE):
        return False
    if _under(target, *SHARED_CODEMIE_MODULES):
        return False
    return not (_under(target, *ROUTER_ONLY_CODEMIE_MODULES) and _under(module, *AUTHENTICATION_IMPORTERS))


def _import_violations(rel_path: str, module: str, target: str, line: int) -> list[Violation]:
    found: list[Violation] = []
    if _under(module, HOST_PACKAGE) and _under(target, ACS_PACKAGE) and not _under(target, *ACS_ENTRY_MODULES):
        found.append(
            Violation(rel_path, line, "package-1", f"imports {target}; use codemie_acs.api, context_api or bootstrap")
        )
    if _under(target, ACS_MODELS) and not _under(module, *ACS_DATA_OWNERS):
        found.append(Violation(rel_path, line, "acs-data", f"imports {target}; only ACS service and repository may"))
    if _package_2_breach(module, target):
        found.append(
            Violation(rel_path, line, "package-2", f"imports {target}; ACS may use only shared codemie modules")
        )
    if _under(module, ACS_HTTP_LAYER) and _under(target, ACS_PACKAGE) and not _under(target, *ACS_ROUTER_TARGETS):
        found.append(
            Violation(rel_path, line, "acs-router", f"imports {target}; rest_api uses only itself and service")
        )
    if _under(module, *ACS_APIS) and _under(target, ACS_LEGACY, ACS_REPOSITORY):
        found.append(Violation(rel_path, line, "acs-api", f"imports {target}; api takes from service only"))
    if _under(module, ACS_SERVICE) and _under(target, ACS_LEGACY):
        found.append(
            Violation(rel_path, line, "acs-service-legacy", f"imports {target}; service reaches legacy via bootstrap")
        )
    return found


def _router_location_violations(rel_path: str, module: str, tree: ast.Module) -> list[Violation]:
    if not _under(module, ACS_PACKAGE) or _under(module, ACS_HTTP_LAYER):
        return []
    lines = [
        line
        for target, line in _imports(rel_path, tree)
        if _under(target, "fastapi") and target.endswith(f".{ROUTER_CLASS}")
    ]
    lines += [n.lineno for n in ast.walk(tree) if isinstance(n, ast.Call) and _call_name(n) == ROUTER_CLASS]
    return [
        Violation(rel_path, line, "acs-router-location", f"uses {ROUTER_CLASS}; ACS routers live in rest_api")
        for line in sorted(set(lines))
    ]


def _is_acs_set_config(node: ast.Call) -> bool:
    setting = _first_str_arg(node)
    return _call_name(node) == "set_config" and setting is not None and setting.lower().startswith("acs.")


def _sets_acs_setting(node: ast.AST) -> bool:
    sql = _str_value(node)
    if sql is not None:
        return bool(ACS_SETTING_SQL.search(sql))
    return isinstance(node, ast.Call) and _is_acs_set_config(node)


def _sets_runtime_setting(node: ast.AST) -> bool:
    sql = _str_value(node)
    if sql is not None:
        return bool(RUNTIME_SETTING_SQL.search(sql))
    return isinstance(node, ast.Call) and _call_name(node) == "set_config" and _first_str_arg(node) is None


def _setting_violations(rel_path: str, tree: ast.Module) -> list[Violation]:
    if rel_path.startswith(ACS_SETTING_OWNERS):
        return []
    in_acs = rel_path.startswith(f"{ACS_PACKAGE}/")
    found: list[Violation] = []
    for node in ast.walk(tree):
        if _sets_acs_setting(node):
            found.append(Violation(rel_path, node.lineno, "acs-setting", "sets an acs.* setting outside ACS owners"))
        elif in_acs and _sets_runtime_setting(node):
            found.append(Violation(rel_path, node.lineno, "acs-setting", "sets a runtime-named setting in ACS"))
    return found


def _literal_breach(rel_path: str, value: str) -> bool:
    matches = [m.lower() for m in ACS_LITERAL.findall(value)]
    if rel_path == POSTGRES_CLIENT:
        return "acs_" in matches
    if not matches:
        return False
    return not any(
        rel_path.startswith(prefix) and value.strip() in allowed for prefix, allowed in SAML_LITERALS.items()
    )


def _literal_violations(rel_path: str, tree: ast.Module) -> list[Violation]:
    if rel_path.startswith(ACS_LITERAL_FREE_ZONES):
        return []
    return [
        Violation(rel_path, node.lineno, "acs-literal", f"string {node.value[:80]!r} names an ACS object")
        for node in ast.walk(tree)
        if isinstance(node, ast.Constant) and isinstance(node.value, str) and _literal_breach(rel_path, node.value)
    ]


def check_module(rel_path: str, source: str) -> list[Violation]:
    tree = ast.parse(source, filename=rel_path)
    module, _ = _module_name(rel_path)
    violations: list[Violation] = []
    for target, line in _imports(rel_path, tree):
        violations.extend(_import_violations(rel_path, module, target, line))
    violations.extend(_router_location_violations(rel_path, module, tree))
    violations.extend(_setting_violations(rel_path, tree))
    violations.extend(_literal_violations(rel_path, tree))
    return violations


def check_src(src_root: Path, host_package: str = HOST_PACKAGE) -> None:
    violations: list[Violation] = []
    host_modules = 0
    for path in sorted(src_root.rglob("*.py")):
        rel_path = path.relative_to(src_root).as_posix()
        host_modules += rel_path.startswith(f"{host_package}/")
        violations.extend(check_module(rel_path, path.read_text(encoding="utf-8")))
    assert host_modules, f"no {host_package} modules scanned under {src_root}"
    assert not violations, "ACS boundary violations:\n" + "\n".join(str(v) for v in violations)


ASSISTANT_MODULE = "codemie/service/assistant/x.py"
SERVICE_MODULE = "codemie_acs/service/s.py"
REPOSITORY_MODULE = "codemie_acs/repository/r.py"
ROUTER_MODULE = "codemie_acs/rest_api/routers/r.py"
ACS_SECURITY_MODULE = "codemie_acs/rest_api/security.py"
HTTP_MODULE = "codemie_acs/rest_api/grants.py"
AUTHENTICATE_IMPORT = "from codemie.rest_api.security.authentication import authenticate\n"
SHARED_IMPORTS = (
    "from codemie.configs.config import config\n"
    "from codemie.configs.logger import logger\n"
    "from codemie.clients.postgres import get_session\n"
    "from codemie.core.exceptions import ExtendedHTTPException\n"
    "from codemie.rest_api.security.user import User\n"
    "from codemie.utils.leader_lock import leader_lock\n"
    "from codemie.configs import config, logger\n"
    "from codemie.service.monitoring.base_monitoring_service import BaseMonitoringService\n"
)
ACS_SETTING_SOURCES = (
    'text("SELECT set_config(\'acs.actor_id\', :v, true)")\n',
    "q = \"SET LOCAL acs.channel = 'web'\"\n",
    "q = 'SET LOCAL \"ACS.actor_id\" = 1'\n",
    "func.set_config(\"acs.reason\", r, True)\n",
    'q = "SET acs.actor_id = 1"\n',
    'q = "set session acs.actor_id = 1"\n',
)
RUNTIME_SETTING_SOURCES = (
    'text("SELECT set_config(:k, :v, true)")\n',
    "func.set_config(name, v, True)\n",
)
ROUTER_IMPORTS = (
    AUTHENTICATE_IMPORT
    + "from codemie_acs.rest_api.schemas import GrantResponse\n"
    + "from codemie_acs.service.facade import grant\n"
)


def test_violation_names_module_line_and_rule() -> None:
    violations = check_module(ASSISTANT_MODULE, "import os\nfrom codemie_acs.service import facade\n")

    assert any(f"{ASSISTANT_MODULE}:2" in str(v) and "package-1" in str(v) for v in violations)


@pytest.mark.parametrize(
    "rel_path,source,rule",
    [
        (ASSISTANT_MODULE, "from codemie_acs.models import AcsGrant\n", "acs-data"),
        (ASSISTANT_MODULE, "from codemie_acs.models import AcsGrant\n", "package-1"),
        (ASSISTANT_MODULE, "from codemie_acs.service import x\n", "package-1"),
        (ASSISTANT_MODULE, "import codemie_acs.models\n", "package-1"),
        (ASSISTANT_MODULE, "from codemie_acs import models\n", "package-1"),
        (ASSISTANT_MODULE, "def f():\n    from codemie_acs.service import x\n", "package-1"),
        (ASSISTANT_MODULE, 'import importlib\nimportlib.import_module("codemie_acs.service")\n', "package-1"),
        *[
            (ASSISTANT_MODULE, source, rule)
            for source in (
                'importlib.import_module(".models", "codemie_acs")\n',
                'importlib.import_module(".models", package="codemie_acs")\n',
                '__import__("codemie_acs.models")\n',
                'importlib.import_module(name="codemie_acs.models")\n',
                'importlib.import_module(name=".models", package="codemie_acs")\n',
                '__import__(name="codemie_acs.models")\n',
            )
            for rule in ("package-1", "acs-data")
        ],
        ("codemie_acs/legacy/__init__.py", "from ..models import M\n", "acs-data"),
        ("codemie_acs/legacy/a.py", "from ..models import M\n", "acs-data"),
        ("codemie_acs/api.py", "from codemie_acs.models import M\n", "acs-data"),
        ("codemie_acs/bootstrap.py", "from codemie_acs.models import M\n", "acs-data"),
        ("codemie_acs/rest_api/routers/r.py", "from codemie_acs.models import M\n", "acs-data"),
        (SERVICE_MODULE, "from codemie.core.ability import Ability\n", "package-2"),
        (SERVICE_MODULE, "from codemie.configs import customer_config\n", "package-2"),
        (SERVICE_MODULE, "import codemie.configs\n", "package-2"),
        (SERVICE_MODULE, AUTHENTICATE_IMPORT, "package-2"),
        (REPOSITORY_MODULE, AUTHENTICATE_IMPORT, "package-2"),
        *[
            (rel_path, source, "acs-router")
            for rel_path in (ROUTER_MODULE, ACS_SECURITY_MODULE, HTTP_MODULE)
            for source in (
                "from codemie_acs.repository import x\n",
                "from codemie_acs.models import M\n",
                "from codemie_acs.legacy import x\n",
            )
        ],
        ("codemie_acs/service/facade.py", "from codemie_acs.legacy import adapter\n", "acs-service-legacy"),
        ("codemie_acs/api.py", "from codemie_acs.legacy.adapter import LegacyAdapter\n", "acs-api"),
        ("codemie_acs/api.py", "from codemie_acs.repository.relation import PAGE_ALIAS\n", "acs-api"),
        ("codemie_acs/context_api.py", "from codemie_acs.repository.mode import read_mode_row\n", "acs-api"),
        (SERVICE_MODULE, "from fastapi import APIRouter\n", "acs-router-location"),
        (REPOSITORY_MODULE, "from fastapi.routing import APIRouter as R\n", "acs-router-location"),
        ("codemie_acs/legacy/a.py", "import fastapi\nrouter = fastapi.APIRouter()\n", "acs-router-location"),
        ("codemie_acs/api.py", "router = APIRouter()\n", "acs-router-location"),
        *[
            (rel_path, source, "acs-setting")
            for rel_path in (ASSISTANT_MODULE, SERVICE_MODULE)
            for source in ACS_SETTING_SOURCES
        ],
        *[(SERVICE_MODULE, source, "acs-setting") for source in RUNTIME_SETTING_SOURCES],
        (ASSISTANT_MODULE, 'q = "SELECT * FROM acs_grant"\n', "acs-literal"),
        (ASSISTANT_MODULE, 'q = "codemie.acs_grant"\n', "acs-literal"),
        (ASSISTANT_MODULE, 'q = "acs.actor_id"\n', "acs-literal"),
        (ASSISTANT_MODULE, 'q = "ACS_GRANT"\n', "acs-literal"),
        ("codemie/clients/postgres.py", 'q = "SELECT mode FROM acs_mode"\n', "acs-literal"),
        ("codemie/enterprise/mcp_auth/_x.py", 'q = "acs_token"\n', "acs-literal"),
        ("codemie/enterprise/mcp_auth/_x.py", 'q = "see acs_url="\n', "acs-literal"),
    ],
)
def test_forbidden(rel_path: str, source: str, rule: str) -> None:
    assert rule in {v.rule for v in check_module(rel_path, source)}


@pytest.mark.parametrize(
    "rel_path,source",
    [
        (ASSISTANT_MODULE, "from codemie_acs.api import grant\nimport codemie_acs.bootstrap\n"),
        (ASSISTANT_MODULE, "from codemie_acs.context_api import attach_request_context\n"),
        (ASSISTANT_MODULE, "from codemie_acs import api, bootstrap\n"),
        (ASSISTANT_MODULE, 'importlib.import_module(".api", "codemie_acs")\n'),
        (SERVICE_MODULE, "q = \"SELECT set_config('search_path', :p, true)\"\n"),
        (SERVICE_MODULE, 'func.set_config("search_path", p, True)\n'),
        ("codemie_acs/service/s.py", "from codemie_acs.models import M\n"),
        ("codemie_acs/service/s.py", "from ..models import M\n"),
        ("codemie_acs/repository/r.py", "import codemie_acs.models\n"),
        ("codemie_acs/repository/r.py", "from ..models import M\n"),
        ("codemie_acs/legacy/a.py", "from codemie.core.ability import Ability\n"),
        ("codemie_acs/service/facade.py", "from codemie_acs.repository.mode import read_mode_row\n"),
        ("codemie_acs/bootstrap.py", "from codemie_acs.legacy.adapter import LegacyAdapter\n"),
        (SERVICE_MODULE, SHARED_IMPORTS),
        (ROUTER_MODULE, ROUTER_IMPORTS),
        (ACS_SECURITY_MODULE, ROUTER_IMPORTS),
        (HTTP_MODULE, ROUTER_IMPORTS + "from fastapi import APIRouter\nrouter = APIRouter()\n"),
        (ROUTER_MODULE, "from codemie_acs.rest_api.security import require_admin\n"),
        ("codemie_acs/testing.py", AUTHENTICATE_IMPORT),
        ("codemie_acs/rest_api/routers/__init__.py", "from .grants import router\n"),
        (ASSISTANT_MODULE, "from fastapi import APIRouter\nrouter = APIRouter()\n"),
    ],
)
def test_allowed(rel_path: str, source: str) -> None:
    assert check_module(rel_path, source) == []


@pytest.mark.parametrize("source", ACS_SETTING_SOURCES)
@pytest.mark.parametrize(
    "rel_path",
    ["codemie/clients/postgres.py", REPOSITORY_MODULE, "external/alembic/versions/abc_acs.py"],
)
def test_acs_setting_allowed(rel_path: str, source: str) -> None:
    assert "acs-setting" not in {v.rule for v in check_module(rel_path, source)}


@pytest.mark.parametrize("source", RUNTIME_SETTING_SOURCES)
@pytest.mark.parametrize("rel_path", [ASSISTANT_MODULE, REPOSITORY_MODULE])
def test_runtime_setting_name_allowed_outside_acs_non_owners(rel_path: str, source: str) -> None:
    assert "acs-setting" not in {v.rule for v in check_module(rel_path, source)}


def test_acs_gap_rule_setting_allowed_in_migrations() -> None:
    source = "op.execute(\"SELECT set_config('acs.gap_rule', 'on', true)\")\n"
    rules = {v.rule for v in check_module("external/alembic/versions/abc_acs.py", source)}

    assert "acs-setting" not in rules


@pytest.mark.parametrize(
    "source",
    [
        "q = f\"SET LOCAL statement_timeout = '{s}s'\"\n",
        "q = \"SET LOCAL lock_timeout = 5\"\n",
        "q = \"SET statement_timeout = 5\"\n",
        "q = \"SET SESSION search_path = public\"\n",
        "q = \"SELECT set_config('search_path', :p, true)\"\n",
    ],
)
def test_other_settings_are_ignored(source: str) -> None:
    assert check_module("codemie/repository/cli_analytics/postgres/x.py", source) == []


@pytest.mark.parametrize(
    "rel_path,source",
    [
        (SERVICE_MODULE, 'q = "acs_grant"\n'),
        ("external/alembic/versions/v.py", 'q = "acs_grant"\n'),
        ("codemie/clients/postgres.py", 'q = "acs.actor_id"\n'),
        (ASSISTANT_MODULE, 'q = "see codemie_acs.api"\n'),
        (ASSISTANT_MODULE, 'q = "tracs_x facs.y"\n'),
        (ASSISTANT_MODULE, 'importlib.import_module("codemie_acs.models")\n'),
        ("codemie/enterprise/mcp_auth/_initiate.py", 'q = f"acs_url={u}"\n'),
        ("codemie/enterprise/mcp_auth/_initiate.py", 'q = f"host={h} " f"acs_url={u}"\n'),
    ],
)
def test_acs_literal_allowed(rel_path: str, source: str) -> None:
    assert "acs-literal" not in {v.rule for v in check_module(rel_path, source)}


def _write(root: Path, rel_path: str, source: str = "") -> None:
    path = root / rel_path
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(source, encoding="utf-8")


def test_real_src_tree_is_clean() -> None:
    check_src(SRC_ROOT)


def test_tree_without_acs_package_passes(tmp_path: Path) -> None:
    _write(tmp_path, "codemie/a.py", "import os\n")

    check_src(tmp_path)


def test_tree_with_empty_acs_package_passes(tmp_path: Path) -> None:
    _write(tmp_path, "codemie/a.py", "import os\n")
    _write(tmp_path, "codemie_acs/__init__.py")

    check_src(tmp_path)


def test_tree_without_host_modules_fails(tmp_path: Path) -> None:
    _write(tmp_path, "codemie_acs/__init__.py")

    with pytest.raises(AssertionError):
        check_src(tmp_path)


def test_tree_violation_is_reported(tmp_path: Path) -> None:
    _write(tmp_path, ASSISTANT_MODULE, "from codemie_acs.models import AcsGrant\n")

    with pytest.raises(AssertionError) as error:
        check_src(tmp_path)

    assert f"{ASSISTANT_MODULE}:1" in str(error.value)
