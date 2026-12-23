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

import hashlib
import json
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from codemie_acs import repository

SNAPSHOT_DIR = Path(__file__).with_name("statement_snapshots")
MANIFEST_PATH = SNAPSHOT_DIR / "statement_manifest.json"
LICENSE_HEADER = (
    (Path(repository.__file__).with_name("sql") / "010_acs_build_row_key.sql").read_text().split("\n\n", 1)[0]
)
GOLDEN_KEYS: tuple[str, ...] = (
    "context.a2a.discover",
    "context.conversation.admin-list.raw",
    "assistant.assistant.read",
    "conversation.conversation.read",
    "skill.skill.read",
    "assistant.list.direct_arm",
    "assistant.list.path_arm",
    "assistant.list.named_user",
    "assistant.list.verbs",
    "assistant.list.raw.filter",
    "conversation.list.path_arm",
    "hosted-application.list.path_arm",
    "assistant.row.fields",
    "assistant.row.operations",
    "permission.effective",
    "permission.provenance",
    "permission.scoped",
)


def snapshot_file_text(sql: str) -> str:
    return f"{LICENSE_HEADER}\n\n{sql}\n"


def statement_digest(text: str) -> str:
    return f"sha256:{hashlib.sha256(text.encode()).hexdigest()}"


def revision_of(texts: Mapping[str, str]) -> str:
    digest = hashlib.sha256()
    for name in sorted(texts):
        digest.update(f"{name}\0{texts[name]}\0".encode())
    return digest.hexdigest()


def expected_manifest(texts: Mapping[str, str]) -> dict[str, Any]:
    return {"statements": {key: statement_digest(text) for key, text in sorted(texts.items())}}


def manifest_text(manifest: Mapping[str, Any]) -> str:
    return json.dumps(manifest, indent=2, sort_keys=True) + "\n"


def expected_golden(texts: Mapping[str, str]) -> dict[str, str]:
    return {key: texts[key] for key in sorted(GOLDEN_KEYS)}


def read_golden(directory: Path = SNAPSHOT_DIR) -> dict[str, str]:
    prefix = f"{LICENSE_HEADER}\n\n"
    return {
        path.stem: path.read_text().removeprefix(prefix).removesuffix("\n") for path in sorted(directory.glob("*.sql"))
    }


def read_manifest(path: Path = MANIFEST_PATH) -> dict[str, Any]:
    return json.loads(path.read_text())
