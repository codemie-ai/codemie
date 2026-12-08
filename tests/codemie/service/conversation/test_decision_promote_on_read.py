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

"""``DecisionService.open_items`` acts on what its read reports: it promotes a legacy pause, else it closes orphaned
assistant decisions, and reads again; a failed step never fails the read (no database: a fake repository and recording
collaborators)."""

from __future__ import annotations

from datetime import datetime
from types import SimpleNamespace

import pytest

from codemie.repository.conversation_decision_repository import OpenFlags
from codemie.service.conversation import decisions
from codemie.service.conversation.decisions import DecisionService

CONVERSATION = SimpleNamespace(id="c-1", user_id="u-1")
OWNER = SimpleNamespace(id="u-1")
DB_NOW = datetime(2026, 1, 1, 12, 0, 0)
LEGACY = OpenFlags(legacy_pause_with_calls=True, orphans=False)
ORPHANS = OpenFlags(legacy_pause_with_calls=None, orphans=True)
BOTH = OpenFlags(legacy_pause_with_calls=True, orphans=True)
CLEAN = OpenFlags(legacy_pause_with_calls=None, orphans=False)


class _Repository:
    """``open_for`` answers the reads it was given, in order; the last one repeats."""

    def __init__(self, *flags: OpenFlags | None) -> None:
        self._reads = [SimpleNamespace(rows=[], db_now=DB_NOW, extra=extra) for extra in flags]
        self.reads = 0

    def open_for(self, conversation_id: str):
        assert conversation_id == CONVERSATION.id
        read = self._reads[min(self.reads, len(self._reads) - 1)]
        self.reads += 1
        return read


def _service(repository: _Repository, promote, end_orphans=None) -> DecisionService:
    return DecisionService(
        repository=lambda: repository,
        owner_of=lambda _: OWNER.id,
        assistant_name=lambda _: None,
        promote_legacy=promote,
        end_orphans=end_orphans or _unexpected,
    )


def _unexpected(_conversation_id: str) -> None:
    raise AssertionError("no orphan close expected")


def test_a_legacy_pause_is_promoted_once_and_the_second_read_is_returned():
    repository = _Repository(LEGACY, CLEAN)
    promoted: list[str] = []

    result = _service(repository, promoted.append).open_items(CONVERSATION, OWNER)

    assert promoted == [CONVERSATION.id]
    assert repository.reads == 2
    assert result.db_now == DB_NOW


@pytest.mark.parametrize("flags", [CLEAN, None])
def test_no_legacy_pause_and_no_orphan_means_no_step_and_one_read(flags):
    repository = _Repository(flags)
    promoted: list[str] = []

    _service(repository, promoted.append).open_items(CONVERSATION, OWNER)

    assert promoted == []
    assert repository.reads == 1


def test_a_failed_promotion_does_not_fail_the_read():
    repository = _Repository(LEGACY, CLEAN)

    def failing(_conversation_id: str) -> None:
        raise RuntimeError("lock timeout")

    result = _service(repository, failing).open_items(CONVERSATION, OWNER)

    assert result.items == []
    assert result.db_now == DB_NOW


def test_orphans_are_closed_once_and_the_second_read_is_returned():
    repository = _Repository(ORPHANS, CLEAN)
    closed: list[str] = []

    result = _service(repository, _unexpected, closed.append).open_items(CONVERSATION, OWNER)

    assert closed == [CONVERSATION.id]
    assert repository.reads == 2
    assert result.db_now == DB_NOW


def test_promotion_runs_first_and_orphans_wait_for_the_next_read():
    repository = _Repository(BOTH, CLEAN)
    promoted: list[str] = []

    _service(repository, promoted.append).open_items(CONVERSATION, OWNER)

    assert promoted == [CONVERSATION.id]
    assert repository.reads == 2


def test_a_failed_close_is_logged_by_type_and_the_first_read_is_returned(monkeypatch):
    repository = _Repository(ORPHANS, CLEAN)
    warnings: list[str] = []
    monkeypatch.setattr(decisions.logger, "warning", warnings.append)

    def failing(_conversation_id: str) -> None:
        raise TimeoutError("lock timeout on secret-row")

    result = _service(repository, _unexpected, failing).open_items(CONVERSATION, OWNER)

    assert repository.reads == 1
    assert result.items == []
    assert len(warnings) == 1
    assert "TimeoutError" in warnings[0] and "secret-row" not in warnings[0]
