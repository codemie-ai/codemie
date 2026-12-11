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

"""Pins for the EPMCDME-17754 consolidated Alembic revisions: chain position and independence from application code."""

from __future__ import annotations

import ast
import importlib
import inspect
from pathlib import Path
from types import ModuleType

import pytest
from alembic.config import Config
from alembic.script import ScriptDirectory

ALEMBIC_DIR = Path(__file__).resolve().parents[3] / "src" / "external" / "alembic"
GATEWAY_AUDIT = "external.alembic.versions.3f7a91c2d4e8_integration_gateway_audit"
CODEMINIONS_SCHEMA = "external.alembic.versions.8b1d5e6f2a90_codeminions_schema"
TURN_KINDS_INDEX = "ix_codeminions_session_events_turn_kinds"


def imports_codemie(module: ModuleType) -> list[str]:
    """Return every ``import codemie...`` / ``from codemie... import`` found in the module's source."""
    tree = ast.parse(Path(module.__file__).read_text(encoding="utf-8"))
    found: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            found += [a.name for a in node.names if a.name.split(".")[0] == "codemie"]
        elif isinstance(node, ast.ImportFrom) and node.level == 0 and (node.module or "").split(".")[0] == "codemie":
            found.append(node.module)
    return found


@pytest.mark.parametrize(
    "module_name, revision, down_revision",
    [
        (GATEWAY_AUDIT, "3f7a91c2d4e8", "9d3b6e0a4f17"),
        (CODEMINIONS_SCHEMA, "8b1d5e6f2a90", "3f7a91c2d4e8"),
    ],
)
def test_revision_chain_and_independence(module_name: str, revision: str, down_revision: str) -> None:
    module = importlib.import_module(module_name)

    assert (module.revision, module.down_revision) == (revision, down_revision)
    assert imports_codemie(module) == []


def _script() -> ScriptDirectory:
    config = Config(str(ALEMBIC_DIR / "alembic.ini"))
    config.set_main_option("script_location", str(ALEMBIC_DIR))
    return ScriptDirectory.from_config(config)


def _module_string_constants(tree: ast.Module) -> dict[str, str]:
    """Module-level ``NAME = "literal"`` assignments, so a call argument can be resolved through its constant."""
    constants: dict[str, str] = {}
    for node in tree.body:
        targets = (
            node.targets if isinstance(node, ast.Assign) else [node.target] if isinstance(node, ast.AnnAssign) else []
        )
        value = getattr(node, "value", None)
        if isinstance(value, ast.Constant) and isinstance(value.value, str):
            constants.update({t.id: value.value for t in targets if isinstance(t, ast.Name)})
    return constants


def _reachable_functions(tree: ast.Module, entry: str) -> list[ast.FunctionDef]:
    """The entry function plus every module-level function it calls, directly or through another one."""
    functions = {n.name: n for n in tree.body if isinstance(n, ast.FunctionDef)}
    seen: list[ast.FunctionDef] = []
    pending = [entry]
    while pending:
        function = functions[pending.pop()]
        if function in seen:
            continue
        seen.append(function)
        pending += [
            n.func.id
            for n in ast.walk(function)
            if isinstance(n, ast.Call) and isinstance(n.func, ast.Name) and n.func.id in functions
        ]
    return seen


def _upgrade_source(module: ModuleType) -> str:
    """Source of ``upgrade`` and of every module-level helper it reaches."""
    tree = ast.parse(Path(module.__file__).read_text(encoding="utf-8"))
    return "\n".join(inspect.getsource(getattr(module, f.name)) for f in _reachable_functions(tree, "upgrade"))


def _created_index_names(module: ModuleType, entry: str) -> list[str]:
    """Names of every ``op.create_index(...)`` reached from the entry function, resolving a module-level constant."""
    tree = ast.parse(Path(module.__file__).read_text(encoding="utf-8"))
    constants = _module_string_constants(tree)
    names: list[str] = []
    for function in _reachable_functions(tree, entry):
        for node in ast.walk(function):
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr == "create_index":
                first = node.args[0] if node.args else next(k.value for k in node.keywords if k.arg == "index_name")
                if isinstance(first, ast.Constant):
                    names.append(first.value)
                elif isinstance(first, ast.Name):
                    names.append(constants.get(first.id, first.id))
    return names


def test_codeminions_schema_is_reachable_from_the_single_head() -> None:
    script = _script()
    heads = script.get_heads()

    assert len(heads) == 1
    assert "8b1d5e6f2a90" in {r.revision for r in script.walk_revisions(base="base", head=heads[0])}


@pytest.mark.parametrize(
    "forbidden",
    [
        "drop_",
        "DROP",
        "INSERT",
        "UPDATE",
        "DELETE",
        "auto_approve",
        "codeminions_approvals",
        "CONCURRENTLY",
        "autocommit_block",
    ],
)
def test_codeminions_schema_upgrade_is_additive_ddl_only(forbidden: str) -> None:
    module = importlib.import_module(CODEMINIONS_SCHEMA)

    assert forbidden not in _upgrade_source(module)


def test_codeminions_schema_upgrade_creates_the_turn_kinds_index_once() -> None:
    module = importlib.import_module(CODEMINIONS_SCHEMA)

    assert _created_index_names(module, "upgrade").count(TURN_KINDS_INDEX) == 1


@pytest.mark.parametrize("label", ["'A2A'", "'BEDROCK_AGENT'"])
def test_codeminions_schema_does_not_restate_mains_assistant_types(label: str) -> None:
    module = importlib.import_module(CODEMINIONS_SCHEMA)

    assert label not in Path(module.__file__).read_text(encoding="utf-8")
