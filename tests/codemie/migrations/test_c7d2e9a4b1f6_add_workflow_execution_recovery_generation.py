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

"""Checks for revision c7d2e9a4b1f6, which adds ``workflow_executions.recovery_generation``."""

from __future__ import annotations

from pathlib import Path
from types import ModuleType
from unittest import mock

import sqlalchemy as sa
from alembic.script import ScriptDirectory

ALEMBIC_DIR = Path(__file__).resolve().parents[3] / "src" / "external" / "alembic"
REVISION_ID = "c7d2e9a4b1f6"


def _revision_module() -> ModuleType:
    return ScriptDirectory(str(ALEMBIC_DIR)).get_revision(REVISION_ID).module


def test_revision_follows_recovery_statuses():
    module = _revision_module()

    assert module.revision == REVISION_ID
    assert module.down_revision == "f0a1b2c3d4e5"


def test_upgrade_sets_lock_timeout_then_adds_nullable_integer_column():
    op = mock.MagicMock()
    module = _revision_module()
    with mock.patch.object(module, "op", op):
        module.upgrade()

    assert [call[0] for call in op.mock_calls] == ["execute", "add_column"]
    assert op.execute.call_args.args == ("SET LOCAL lock_timeout = '10s'",)
    table, column = op.add_column.call_args.args
    assert table == "workflow_executions"
    assert isinstance(column, sa.Column)
    assert column.name == "recovery_generation"
    assert isinstance(column.type, sa.Integer)
    assert column.nullable is True
    assert column.server_default is None


def test_downgrade_drops_the_column():
    op = mock.MagicMock()
    module = _revision_module()
    with mock.patch.object(module, "op", op):
        module.downgrade()

    op.drop_column.assert_called_once_with("workflow_executions", "recovery_generation")
    assert len(op.mock_calls) == 1
