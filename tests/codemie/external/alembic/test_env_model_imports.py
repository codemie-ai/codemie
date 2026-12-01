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

"""alembic's env.py puts every table into ``target_metadata``, or autogenerate would emit a ``drop_table`` for it."""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import pytest

ENV_PATH = Path(__file__).resolve().parents[4] / "src" / "external" / "alembic" / "env.py"

# A fresh interpreter: in this one other tests may already have imported the models, which fills the shared
# SQLModel metadata whatever env.py imports.
_PROBE = """
import importlib.util, sys
from unittest.mock import MagicMock, patch
import alembic
spec = importlib.util.spec_from_file_location("alembic_env_under_test", sys.argv[1])
module = importlib.util.module_from_spec(spec)
with patch.object(alembic, "context", MagicMock()):
    spec.loader.exec_module(module)
print("TABLES=" + ",".join(sorted(module.target_metadata.tables)))
"""


@pytest.fixture(scope="module")
def env_tables() -> set[str]:
    result = subprocess.run(
        [sys.executable, "-c", _PROBE, str(ENV_PATH)], capture_output=True, text=True, timeout=300, check=False
    )
    lines = [line for line in result.stdout.splitlines() if line.startswith("TABLES=")]
    assert result.returncode == 0 and lines, result.stderr[-2000:]
    return set(lines[-1].removeprefix("TABLES=").split(","))


def test_the_runtime_contract_findings_table_is_in_the_autogenerate_metadata(env_tables):
    assert "workflow_execution_state_findings" in env_tables
