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

"""Checks for the ``workflowexecutionstatusenum`` PostgreSQL type and the migrations that build it.

SQLAlchemy stores enum member *names*, so every ``WorkflowExecutionStatusEnum`` member name must be a
label of the database type. A member added to the model without a migration fails on the first write.
"""

from __future__ import annotations

import re
from types import ModuleType
from pathlib import Path
from unittest import mock

from alembic.script import ScriptDirectory

from codemie.core.workflow_models.workflow_execution import WorkflowExecutionStatusEnum

ENUM_NAME = "workflowexecutionstatusenum"
ALEMBIC_DIR = Path(__file__).resolve().parents[3] / "src" / "external" / "alembic"
REVISION_ID = "f0a1b2c3d4e5"

_CREATE_ENUM = re.compile(r"sa\.Enum\((?P<labels>[^)]*?)name=['\"]" + ENUM_NAME + r"['\"]", re.DOTALL)
_ADD_VALUE = re.compile(r"ALTER TYPE " + ENUM_NAME + r" ADD VALUE IF NOT EXISTS '(?P<label>\w+)'")


def _revision_module() -> ModuleType:
    return ScriptDirectory(str(ALEMBIC_DIR)).get_revision(REVISION_ID).module


def _database_labels() -> set[str]:
    """Collect the labels that the migrations create or add to the enum type."""
    labels: set[str] = set()
    for path in (ALEMBIC_DIR / "versions").glob("*.py"):
        source = path.read_text()
        if ENUM_NAME not in source:
            continue
        for match in _CREATE_ENUM.finditer(source):
            labels.update(re.findall(r"'(\w+)'", match.group("labels")))
        labels.update(_ADD_VALUE.findall(source))
    return labels


def test_upgrade_adds_both_recovery_labels_idempotently():
    op = mock.MagicMock()
    module = _revision_module()
    with mock.patch.object(module, "op", op):
        module.upgrade()

    assert [c.args[0] for c in op.execute.call_args_list] == [
        f"ALTER TYPE {ENUM_NAME} ADD VALUE IF NOT EXISTS 'RECOVERING'",
        f"ALTER TYPE {ENUM_NAME} ADD VALUE IF NOT EXISTS 'NEEDS_TRIAGE'",
    ]


def test_downgrade_keeps_labels_and_rewrites_their_rows_to_failed():
    # Postgres cannot drop an enum value, so downgrade leaves the labels in the type and only moves the rows
    # that hold them to FAILED (older code cannot load them). The SQL itself is checked in
    # tests/external/alembic/test_workflow_recovery_statuses_migration.py.
    op = mock.MagicMock()
    module = _revision_module()
    with mock.patch.object(module, "op", op):
        module.downgrade()

    statements = [c.args[0] for c in op.execute.call_args_list]
    assert statements
    assert all(s.startswith("UPDATE ") and "'FAILED'" in s for s in statements)
    assert not any("DROP" in s.upper() or "ALTER TYPE" in s.upper() for s in statements)


def test_every_status_member_is_a_database_label():
    missing = {member.name for member in WorkflowExecutionStatusEnum} - _database_labels()

    assert not missing, f"No migration adds these {ENUM_NAME} labels: {sorted(missing)}"
