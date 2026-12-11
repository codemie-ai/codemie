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


"""The gateway and the sandbox port never name the sandbox vendor: only the provider package may."""

from __future__ import annotations

import re
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[4]
SRC = REPO_ROOT / "src" / "codemie"
CM = SRC / "service" / "codeminions"

VENDOR_WORDS = re.compile(r"(?i)atespace|actor\.ate\.dev|substrate")

SCOPE = (
    SRC / "service" / "integration_gateway",
    REPO_ROOT / "integration-gateway",
    *sorted((SRC / "rest_api" / "routers").glob("integration_gateway*.py")),
    SRC / "rest_api" / "integration_gateway_app.py",
    SRC / "rest_api" / "security" / "gateway_caller_verifier.py",
    SRC / "service" / "integration_llm",
    SRC / "service" / "integration_audit",
    SRC / "service" / "integration_credentials",
    CM / "sandbox",
    CM / "gateway_caller_kind.py",
    CM / "gateway_approvals.py",
)

# The provider's own vocabulary (and 17375-owned columns) lives here; never scanned.
EXEMPT = (
    CM / "sandbox" / "substrate",
    CM / "sandbox" / "providers.py",
    CM / "substrate",
    CM / "wiring.py",
    CM / "sessions",
)


def _is_exempt(path: Path) -> bool:
    return any(path == e or e in path.parents for e in EXEMPT)


def scan_file(path: Path, root: Path) -> list[str]:
    """Return `file:line: text` for every line of a text file that names the vendor."""
    try:
        text = path.read_text(encoding="utf-8")
    except (UnicodeDecodeError, OSError):
        return []  # binary or unreadable: not text, nothing to scan
    return [
        f"{path.relative_to(root)}:{number}: {line.strip()}"
        for number, line in enumerate(text.splitlines(), start=1)
        if VENDOR_WORDS.search(line)
    ]


def _scope_files() -> list[Path]:
    files: list[Path] = []
    for entry in SCOPE:
        candidates = [entry] if entry.is_file() else [p for p in entry.rglob("*") if p.is_file()]
        files += [p for p in candidates if "__pycache__" not in p.parts and not _is_exempt(p)]
    return sorted(set(files))


def test_scanner_flags_planted_vendor_names(tmp_path):
    planted = tmp_path / "planted.py"
    planted.write_text("ok = 1\nx = 'atespace'\ny = 'https://actor.ate.dev'\nz = 'SubStrate'\n", encoding="utf-8")

    hits = scan_file(planted, tmp_path)

    assert [h.split(":")[1] for h in hits] == ["2", "3", "4"]


@pytest.mark.parametrize("entry", SCOPE, ids=lambda p: str(p.relative_to(REPO_ROOT)))
def test_every_scoped_path_exists(entry):
    assert entry.exists(), f"{entry.relative_to(REPO_ROOT)} moved or was removed; update the guard scope"


def test_gateway_and_sandbox_port_never_name_the_vendor():
    hits = [hit for path in _scope_files() for hit in scan_file(path, REPO_ROOT)]
    assert not hits, "sandbox vendor names outside the provider package:\n" + "\n".join(hits)
