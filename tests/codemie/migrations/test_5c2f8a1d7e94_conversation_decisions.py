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

"""Unit tests for the conversation_decisions migration (recorded ``op`` calls, and the model it must match).

The table is shared by every decision source: it has no foreign key to a source's tables.
"""

from __future__ import annotations

import importlib
from pathlib import Path

import pytest
from alembic.script import ScriptDirectory

from codemie.rest_api.models.conversation_decision import ConversationDecision
from codemie.rest_api.models.conversation_pause import ConversationPendingToolCallRow

MODULE = "external.alembic.versions.5c2f8a1d7e94_conversation_decisions"
DECISIONS = "conversation_decisions"
PAUSES = "conversation_pending_tool_calls"


class _CountResult:
    def one(self) -> tuple[int, int]:
        return (0, 0)

    def all(self) -> list:
        return []


class _BindRecorder:
    """The bind the upgrade counts the moved and skipped pauses on."""

    def __init__(self) -> None:
        self.statements: list[str] = []

    def execute(self, statement, *args, **kwargs) -> _CountResult:
        self.statements.append(str(statement))
        return _CountResult()


class _OpRecorder:
    def __init__(self) -> None:
        self.calls: list[tuple[str, tuple, dict]] = []
        self.bind = _BindRecorder()

    def get_bind(self) -> _BindRecorder:
        return self.bind

    def __getattr__(self, name: str):
        def record(*args, **kwargs) -> None:
            self.calls.append((name, args, kwargs))

        return record


def _run(monkeypatch: pytest.MonkeyPatch, direction: str) -> _OpRecorder:
    module = importlib.import_module(MODULE)
    recorder = _OpRecorder()
    monkeypatch.setattr(module, "op", recorder)
    getattr(module, direction)()
    return recorder


def _kinds(recorder: _OpRecorder) -> list[str]:
    return [kind for kind, _, _ in recorder.calls]


def _created(recorder: _OpRecorder) -> tuple:
    return next(args for kind, args, _ in recorder.calls if kind == "create_table")


def test_revision_chains_on_the_previous_head_and_precedes_the_turn_columns() -> None:
    module = importlib.import_module(MODULE)
    versions = Path(importlib.import_module("external.alembic.versions").__path__[0])
    script = ScriptDirectory(str(versions.parent))
    assert (module.revision, module.down_revision) == ("5c2f8a1d7e94", "22f1d8cff3dc")
    assert script.get_revision("9d3b6e0a4f17").down_revision == "5c2f8a1d7e94"


def test_upgrade_creates_the_table_with_a_foreign_key_to_conversations_only(monkeypatch: pytest.MonkeyPatch) -> None:
    up = _run(monkeypatch, "upgrade")
    args = _created(up)
    assert args[0] == DECISIONS
    targets = {
        element.target_fullname for item in args[1:] for element in getattr(item, "elements", ()) if element is not None
    } | {fk.target_fullname for item in args[1:] for fk in getattr(item, "foreign_keys", ())}
    assert targets == {"conversations.id"}


def test_upgrade_sets_the_lock_timeout_first(monkeypatch: pytest.MonkeyPatch) -> None:
    up = _run(monkeypatch, "upgrade")
    kind, args, _ = up.calls[0]
    assert (kind, str(args[0])) == ("execute", "SET LOCAL lock_timeout = '5s'")


def test_upgrade_moves_the_items_and_keeps_the_column(monkeypatch: pytest.MonkeyPatch) -> None:
    up = _run(monkeypatch, "upgrade")
    kinds = _kinds(up)
    assert "drop_column" not in kinds
    added = [(args[0], args[1].name) for kind, args, _ in up.calls if kind == "add_column"]
    assert added == [(PAUSES, "group_id")]
    statements = [str(args[0]) for kind, args, _ in up.calls if kind == "execute"][1:]
    assert len(statements) == 3
    assert all("decisions" not in s.replace(DECISIONS, "") and "p.access" not in s for s in statements)
    assert any("p.items" in s for s in statements)
    assert any("pause_group" in s for s in statements)
    assert "drop_table" not in kinds


def test_upgrade_columns_and_indexes_match_the_model(monkeypatch: pytest.MonkeyPatch) -> None:
    up = _run(monkeypatch, "upgrade")
    table_args = _created(up)
    migrated = {column.name: column for column in table_args[1:] if hasattr(column, "nullable")}
    model = ConversationDecision.__table__
    assert set(migrated) == set(model.c.keys())
    for name, column in migrated.items():
        assert column.nullable == model.c[name].nullable, name
    assert not model.c["session_id"].foreign_keys
    indexes = {
        args[0]: (args[2], kwargs.get("unique", False), str(kwargs.get("postgresql_where")))
        for kind, args, kwargs in up.calls
        if kind == "create_index"
    }
    assert len(indexes) == 6
    expected = {
        index.name: (
            [column.name for column in index.columns],
            bool(index.unique),
            str(index.dialect_options["postgresql"]["where"]),
        )
        for index in model.indexes
    }
    assert indexes == expected


def test_downgrade_drops_the_graph_link_and_the_table_without_rebuilding_the_items(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    module = importlib.import_module(MODULE)
    down = _run(monkeypatch, "downgrade")
    kinds = _kinds(down)

    assert kinds[-1] == "drop_table"
    assert down.calls[-1][1] == (DECISIONS,)
    assert "add_column" not in kinds
    assert "execute" not in kinds  # the half-decided pauses are ended on the bind, not through op.execute
    assert any("conversation_decisions" in sql and "state IN" in sql for sql in down.bind.statements)
    assert not hasattr(module, "RESTORE_PAUSE_CALLS")
    assert ("drop_column", (PAUSES, "group_id"), {}) in down.calls
    assert "create_table" not in kinds


def test_pause_model_maps_the_items_and_the_graph_link() -> None:
    columns = set(ConversationPendingToolCallRow.__table__.c.keys())
    assert {"group_id", "items"} <= columns
    assert columns.isdisjoint({"decisions", "access"})
