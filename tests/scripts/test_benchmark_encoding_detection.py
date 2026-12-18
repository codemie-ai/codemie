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

"""Guard for scripts/benchmark_encoding_detection.py (EPMCDME-16938).

The benchmark is not part of the pytest run, so a renamed or moved application name breaks it unseen.
This test runs no benchmark and measures no time. It only checks that every application name the script
takes still exists.
"""

import ast
import importlib.util
import logging
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[2] / "scripts" / "benchmark_encoding_detection.py"
OPTIONAL_DEPS = {"charset_normalizer"}  # the script handles its absence


@pytest.fixture(scope="module")
def script_module():
    spec = importlib.util.spec_from_file_location("benchmark_encoding_detection", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture(scope="module")
def deps(script_module):
    try:
        yield script_module.load_deps()
    finally:
        logging.disable(logging.NOTSET)  # load_deps silences logging for the whole process


@pytest.fixture(scope="module")
def tree():
    return ast.parse(SCRIPT.read_text(encoding="utf-8"))


def _chain(node: ast.AST) -> list[str] | None:
    """Return ["deps", "mcs", "x"] for deps.mcs.x, or None when the base is not a plain name."""
    parts: list[str] = []
    while isinstance(node, ast.Attribute):
        parts.append(node.attr)
        node = node.value
    if isinstance(node, ast.Name):
        return [node.id, *reversed(parts)]
    return None


def _resolve(root, names: list[str]) -> None:
    target = root
    for name in names:
        assert hasattr(target, name), f"{name!r} is missing on {target!r}"
        target = getattr(target, name)


def test_every_deps_attribute_the_script_reads_exists(deps, tree):
    chains = {
        tuple(chain[1:])
        for node in ast.walk(tree)
        if isinstance(node, ast.Attribute) and (chain := _chain(node)) and chain[0] == "deps" and len(chain) > 1
    }

    assert chains, "the script no longer reads anything from deps; this guard is stale"
    for names in sorted(chains):
        if names[0] in OPTIONAL_DEPS:
            continue
        _resolve(deps, list(names))


def test_every_patched_name_exists(deps, tree):
    patched = []
    for node in ast.walk(tree):
        if not (isinstance(node, ast.Call) and _chain(node.func) == ["patch", "object"] and len(node.args) >= 2):
            continue
        target, name = _chain(node.args[0]), node.args[1]
        if target and target[0] == "deps" and isinstance(name, ast.Constant):
            patched.append((target[1:], name.value))

    assert patched, "the script no longer patches anything; this guard is stale"
    for target, name in patched:
        _resolve(deps, [*target, name])


def test_every_cache_service_method_the_script_calls_exists(deps, tree):
    methods = {
        chain[1]
        for node in ast.walk(tree)
        if isinstance(node, ast.Attribute) and (chain := _chain(node)) and chain[0] == "service" and len(chain) == 2
    }

    assert methods, "the script no longer calls the cache service; this guard is stale"
    for method in sorted(methods):
        assert hasattr(deps.mcs.MarkdownCacheService, method), f"MarkdownCacheService has no {method!r}"
