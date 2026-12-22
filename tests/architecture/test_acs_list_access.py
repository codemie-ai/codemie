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
import os
import subprocess
import sys
from pathlib import Path

SRC_ROOT = Path(__file__).resolve().parents[2] / "src"
LEGACY_DIR = SRC_ROOT / "codemie_acs" / "legacy"


def test_no_legacy_module_builds_a_list_access_itself():
    constructed = [
        path.name
        for path in LEGACY_DIR.glob("*.py")
        if any(
            isinstance(node, ast.Call) and getattr(node.func, "id", None) == "ListAccess"
            for node in ast.walk(ast.parse(path.read_text(encoding="utf-8")))
        )
    ]

    assert constructed == []


def test_host_list_access_imports_first_in_fresh_interpreter():
    result = subprocess.run(
        [sys.executable, "-c", "import codemie.service.assistant.list_access"],
        env={**os.environ, "PYTHONPATH": str(SRC_ROOT)},
        capture_output=True,
        text=True,
        check=False,
    )

    assert result.returncode == 0, result.stderr[-2000:]
