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

"""The stop kind literal lives once, in channel/outbox.py; every other module imports STOP_KIND."""

from __future__ import annotations

import re
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[4]
SRC = REPO_ROOT / "src" / "codemie"

STOP_LITERAL = re.compile(r"""["']session\.stop["']""")

# Where the literal may appear: its one definition, and the vendored wire contract.
ALLOWED = (SRC / "service" / "codeminions" / "channel" / "outbox.py", SRC / "clients" / "codeminions_contract")


def _is_allowed(path: Path) -> bool:
    return any(path == a or a in path.parents for a in ALLOWED)


def test_stop_kind_literal_is_defined_once():
    hits = []
    for path in sorted(SRC.rglob("*.py")):
        if _is_allowed(path):
            continue
        for number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), start=1):
            if STOP_LITERAL.search(line):
                hits.append(f"{path.relative_to(REPO_ROOT)}:{number}: {line.strip()}")
    assert not hits, "session.stop literal outside channel/outbox.py:\n" + "\n".join(hits)
