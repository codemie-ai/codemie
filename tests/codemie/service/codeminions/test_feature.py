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

from __future__ import annotations

import ast
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from codemie.configs.customer_config import CustomerConfig
from codemie.core.exceptions import ExtendedHTTPException
from codemie.rest_api.security.codeminions_gate import require_codeminions_enabled
from codemie.service.codeminions import feature
from codemie.service.codeminions.sessions.reconcile import Reconciler

CODEMINIONS_DIR = Path(feature.__file__).parent
BANNED = ("codemie.rest_api.security", "codemie.rest_api.routers")


@pytest.mark.parametrize("value", [True, False])
def test_codeminions_enabled_follows_customer_config(value):
    with patch.object(CustomerConfig, "is_feature_enabled", return_value=value) as m:
        assert feature.codeminions_enabled() is value
    m.assert_called_once_with("codeminions")


@pytest.mark.asyncio
@pytest.mark.parametrize("value", [True, False])
async def test_one_patch_flips_gate_and_reconciler(value):
    runtime = MagicMock()
    runtime.availability = AsyncMock(return_value=MagicMock(available=True))
    reconciler = Reconciler.__new__(Reconciler)
    reconciler._runtime = runtime
    with patch("codemie.service.codeminions.feature.codeminions_enabled", return_value=value):
        assert await reconciler._enabled() is value
        if value:
            assert require_codeminions_enabled() is None
        else:
            with pytest.raises(ExtendedHTTPException) as exc:
                require_codeminions_enabled()
            assert exc.value.code == 404


def _runtime_imports(path: Path) -> list[str]:
    tree = ast.parse(path.read_text())
    names: list[str] = []

    def visit(nodes):
        for node in nodes:
            if isinstance(node, ast.If) and "TYPE_CHECKING" in ast.unparse(node.test):
                visit(node.orelse)
                continue
            if isinstance(node, ast.Import):
                names.extend(a.name for a in node.names)
            elif isinstance(node, ast.ImportFrom) and node.module:
                names.append(node.module)
            for child in ast.iter_child_nodes(node):
                visit([child])

    visit(tree.body)
    return names


def test_no_codeminions_module_imports_security_or_routers():
    offenders = [
        f"{p.relative_to(CODEMINIONS_DIR)}: {name}"
        for p in CODEMINIONS_DIR.rglob("*.py")
        for name in _runtime_imports(p)
        if name.startswith(BANNED)
    ]
    assert offenders == []


def test_feature_module_imports_only_customer_config():
    imports = [n for n in _runtime_imports(Path(feature.__file__)) if n != "__future__"]
    assert imports == ["codemie.configs.customer_config"]
