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

import os
import subprocess
import sys
from pathlib import Path

_REPO_ROOT = Path(__file__).resolve().parents[3]
_SRC_DIR = str(_REPO_ROOT / "src")

_PROBE_SCRIPT = """
import sys
from unittest.mock import MagicMock, patch

for _missing_pkg in ("tree_sitter_languages", "python_calamine"):
    try:
        __import__(_missing_pkg)
    except ImportError:
        sys.modules[_missing_pkg] = MagicMock()

from codemie_acs.rest_api.schemas import AcsMode
from codemie_acs.service import facade

assert facade.implementation(AcsMode.LEGACY) is None, "legacy implementation registered before main import"

mock_engine = MagicMock()
mock_engine.__enter__ = MagicMock(return_value=mock_engine)
mock_engine.__exit__ = MagicMock(return_value=False)

with patch("codemie.clients.postgres.PostgresClient.get_engine", return_value=mock_engine):
    with patch("codemie.rest_api.utils.state_import.StateImportService.import_indexes"):
        import codemie.rest_api.main

from codemie_acs.legacy.adapter import LegacyAdapter
from codemie_acs.rest_api.security import acs_error_handler
from codemie_acs.service.errors import AcsError

assert isinstance(facade.implementation(AcsMode.LEGACY), LegacyAdapter), "main import did not register LegacyAdapter"
handlers = codemie.rest_api.main.app.exception_handlers
assert handlers.get(AcsError) is acs_error_handler, "main import did not register the ACS error handler"

print("PROBE_OK")
"""


def test_main_import_installs_the_legacy_acs_adapter_and_error_handler():
    env = dict(os.environ)
    existing_pythonpath = env.get("PYTHONPATH", "")
    env["PYTHONPATH"] = os.pathsep.join(p for p in (_SRC_DIR, existing_pythonpath) if p)

    result = subprocess.run(
        [sys.executable, "-c", _PROBE_SCRIPT],
        env=env,
        capture_output=True,
        text=True,
        timeout=90,
    )

    assert result.returncode == 0, f"probe subprocess failed\nstdout:\n{result.stdout}\nstderr:\n{result.stderr}"
    assert "PROBE_OK" in result.stdout
