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

"""Unit tests for the conversation turn columns migration (recorded ``op`` calls)."""

from __future__ import annotations

import importlib

import pytest

MODULE = "external.alembic.versions.9d3b6e0a4f17_conversation_turn_columns"
CONVERSATIONS = "conversations"


class _OpRecorder:
    def __init__(self) -> None:
        self.calls: list[tuple[str, tuple, dict]] = []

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


def test_revision_chains_on_the_decisions_revision() -> None:
    module = importlib.import_module(MODULE)
    assert (module.revision, module.down_revision) == ("9d3b6e0a4f17", "5c2f8a1d7e94")


def test_upgrade_sets_the_lock_timeout_then_adds_the_four_columns(monkeypatch: pytest.MonkeyPatch) -> None:
    up = _run(monkeypatch, "upgrade")
    kind, args, _ = up.calls[0]
    assert (kind, str(args[0])) == ("execute", "SET LOCAL lock_timeout = '5s'")
    added = [(args[0], args[1]) for kind, args, _ in up.calls[1:] if kind == "add_column"]
    assert [kind for kind, _, _ in up.calls[1:]] == ["add_column"] * 4
    assert [(table, column.name) for table, column in added] == [
        (CONVERSATIONS, "active_turn_id"),
        (CONVERSATIONS, "active_turn_source"),
        (CONVERSATIONS, "active_turn_owner"),
        (CONVERSATIONS, "turn_stop_requested"),
    ]
    columns = {column.name: column for _, column in added}
    assert all(columns[name].nullable for name in ("active_turn_id", "active_turn_source", "active_turn_owner"))
    assert type(columns["active_turn_owner"].type).__name__ == "BigInteger"
    stop = columns["turn_stop_requested"]
    assert not stop.nullable
    assert str(stop.server_default.arg) == "false"


def test_downgrade_drops_the_four_columns(monkeypatch: pytest.MonkeyPatch) -> None:
    down = _run(monkeypatch, "downgrade")
    assert [(kind, args) for kind, args, _ in down.calls] == [
        ("drop_column", (CONVERSATIONS, name))
        for name in ("turn_stop_requested", "active_turn_owner", "active_turn_source", "active_turn_id")
    ]
