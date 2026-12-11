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

"""Outside the provider package, code says "scope" and "sandbox platform", never the provider's own words."""

from __future__ import annotations

import re
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[4]
SRC = REPO_ROOT / "src" / "codemie"
CM = SRC / "service" / "codeminions"

PROVIDER_WORDS = re.compile(r"(?i)substrate|atespace|actor\.ate\.dev|ACTOR_STATE_|atenet")

# Where the provider's own vocabulary lives.
EXCLUDED = (CM / "sandbox" / "substrate", CM / "sandbox" / "providers.py", CM / "wiring.py")


def _is_excluded(path: Path) -> bool:
    return any(path == e or e in path.parents for e in EXCLUDED)


def _scan_files() -> list[Path]:
    files = [p for p in CM.rglob("*.py") if not _is_excluded(p)]
    files += [
        SRC / "configs" / "config.py",
        SRC / "rest_api" / "main.py",
        SRC / "rest_api" / "models" / "codeminions.py",
        SRC / "service" / "customer_config_declarations.py",
    ]
    files += (SRC / "repository").glob("codeminions_*.py")
    return sorted(set(files))


def test_provider_names_stay_inside_the_provider_package():
    hits = []
    for path in _scan_files():
        for number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), start=1):
            if PROVIDER_WORDS.search(line):
                hits.append(f"{path.relative_to(REPO_ROOT)}:{number}: {line.strip()}")
    assert not hits, "provider names outside the provider package:\n" + "\n".join(hits)
