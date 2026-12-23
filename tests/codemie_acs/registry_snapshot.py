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

"""Run this file to refresh the snapshot of the shipped registry."""

from __future__ import annotations

import hashlib
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Any, Final

from codemie_acs.service.registry.entries import Registry
from codemie_acs.service.registry.rows import (
    Row,
    operation_rows,
    permission_rows,
    role_permission_rows,
    role_rows,
    type_rule_rows,
)
from codemie_acs.service.registry.shipped import SHIPPED_REGISTRY

SNAPSHOT_PATH: Final = Path(__file__).with_name("registry_snapshot.txt")
SYNCED_ROWS: Final[Mapping[str, Callable[[Registry], list[Row]]]] = {
    "acs_permission": permission_rows,
    "acs_type_rule": type_rule_rows,
    "acs_operation": operation_rows,
    "acs_role": role_rows,
    "acs_role_permission": role_permission_rows,
}


def _row_text(row: Mapping[str, Any]) -> str:
    return " | ".join(f"{column}={value}" for column, value in row.items() if value is not None and value is not False)


def snapshot_text(registry: Registry) -> str:
    sections = [
        "\n".join([f"[{table}]", *sorted(_row_text(row) for row in rows(registry))])
        for table, rows in SYNCED_ROWS.items()
    ]
    body = "\n\n".join(sections)
    digest = hashlib.sha256(body.encode()).hexdigest()
    return f"revision: {registry.revision}\ndigest: sha256:{digest}\n\n{body}\n"


if __name__ == "__main__":
    SNAPSHOT_PATH.write_text(snapshot_text(SHIPPED_REGISTRY))
