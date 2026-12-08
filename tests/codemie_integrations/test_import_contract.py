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

"""The pure core ``codemie_integrations`` must not import I/O, ORM or platform code.

The contract lives in ``.importlinter``. The negative cases run ``lint-imports`` on a copy of it
against a throw-away ``codemie_integrations`` package that breaks the rule; the positive case
runs the real config on the real tree.
"""

import shutil
import subprocess
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
CONFIG = REPO_ROOT / ".importlinter"
LINT_IMPORTS = shutil.which("lint-imports", path=str(Path(__import__("sys").executable).parent))


def _run(cwd: Path, config: Path) -> subprocess.CompletedProcess:
    return subprocess.run(  # noqa: S603
        [LINT_IMPORTS, str(config)],
        cwd=cwd,
        capture_output=True,
        text=True,
        check=False,
        timeout=300,
    )


@pytest.mark.parametrize(
    "forbidden_import",
    [
        "codemie",
        "codemie_tools",
        "langchain_core",
        "requests",
        "httpx",
        "sqlalchemy",
        "sqlmodel",
        "psycopg2",
        "asyncpg",
        # Datastore clients and other I/O clients the backend depends on (spec What 3: no database driver, no I/O).
        "elasticsearch",
        "redis",
        "aiohttp",
        "urllib3",
        "boto3",
        "botocore",
        "fastapi",
    ],
)
def test_contract_fires_on_forbidden_import(tmp_path: Path, forbidden_import: str):
    package = tmp_path / "codemie_integrations"
    package.mkdir()
    (package / "__init__.py").write_text("")
    (package / "bad.py").write_text(f"import {forbidden_import}\n")
    config = tmp_path / ".importlinter"
    shutil.copy(CONFIG, config)

    result = _run(tmp_path, config)

    assert result.returncode != 0, result.stdout + result.stderr
    assert "BROKEN" in result.stdout


def test_contract_passes_on_real_tree():
    result = _run(REPO_ROOT, CONFIG)

    assert result.returncode == 0, result.stdout + result.stderr
