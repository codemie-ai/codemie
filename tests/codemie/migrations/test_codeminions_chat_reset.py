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

"""The codeminions_chat_reset migration (EPMCDME-19144): the three Clear columns of the sessions table."""

from __future__ import annotations

import importlib
from pathlib import Path

from alembic.script import ScriptDirectory

MODULE = "external.alembic.versions.c7d1f3a5b9e2_codeminions_chat_reset"
COLUMNS = [
    "reset_epoch",
    "reset_seq",
    "reset_owed",
]


class _OpRecorder:
    def __init__(self) -> None:
        self.calls: list[tuple[str, tuple]] = []

    def add_column(self, table_name, column):
        self.calls.append(("add_column", (table_name, column)))

    def drop_column(self, table_name, column_name):
        self.calls.append(("drop_column", (table_name, column_name)))


def _run(monkeypatch, step: str) -> _OpRecorder:
    module = importlib.import_module(MODULE)
    recorder = _OpRecorder()
    monkeypatch.setattr(module, "op", recorder)
    getattr(module, step)()
    return recorder


def test_upgrade_adds_the_three_columns_and_only_the_epoch_is_not_null_with_a_default(monkeypatch):
    calls = _run(monkeypatch, "upgrade").calls

    assert [column.name for _, (_, column) in calls] == COLUMNS
    assert {table for _, (table, _) in calls} == {"codeminions_sessions"}
    by_name = {column.name: column for _, (_, column) in calls}
    assert by_name["reset_epoch"].nullable is False
    assert str(by_name["reset_epoch"].server_default.arg) == "0"
    assert all(by_name[name].nullable for name in COLUMNS[1:])


def test_downgrade_drops_exactly_those_columns(monkeypatch):
    dropped = [column for _, (_, column) in _run(monkeypatch, "downgrade").calls]

    assert sorted(dropped) == sorted(COLUMNS)


def test_the_revision_chains_onto_the_workflow_recovery_revision_with_one_head():
    script = ScriptDirectory(str(Path(__file__).resolve().parents[3] / "src" / "external" / "alembic"))

    assert script.get_revision("c7d1f3a5b9e2").down_revision == "5b8e3a7c9d14"
    assert script.get_heads() == ["c7d1f3a5b9e2"]
