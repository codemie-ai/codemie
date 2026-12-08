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

"""The process's advisory-lock key and the assistant liveness check, on a fake session."""

from __future__ import annotations

import pytest

from codemie.service.conversation.turns import TurnRow
from codemie.service.live_wake import process_lock
from codemie.triggers.node_controller import TRIGGER_ENGINE_LOCK_ID

INT4_MIN, INT4_MAX = -(2**31), 2**31 - 1


class FakeResult:
    def __init__(self, value) -> None:
        self.value = value

    def scalar(self):
        return self.value


class FakeSession:
    def __init__(self, held: bool) -> None:
        self.held = held
        self.statements: list[tuple[str, dict]] = []
        self.closed = False

    def __enter__(self):
        return self

    def __exit__(self, *exc) -> None:
        self.closed = True

    def execute(self, statement, params=None):
        self.statements.append((str(statement), params))
        return FakeResult(self.held)


@pytest.fixture
def sessions(monkeypatch):
    made: list[FakeSession] = []
    outcome = {"held": False}

    def factory(_engine):
        session = FakeSession(outcome["held"])
        made.append(session)
        return session

    monkeypatch.setattr(process_lock, "Session", factory)
    monkeypatch.setattr(process_lock.PostgresClient, "get_engine", lambda: object())
    return made, outcome


def _row(owner: int | None) -> TurnRow:
    return TurnRow("c-1", "r-1", "assistant", owner, False)


def test_keys_fit_the_two_int4_lock_form():
    assert INT4_MIN <= process_lock.NAMESPACE <= INT4_MAX
    assert INT4_MIN <= process_lock.PROCESS_KEY <= INT4_MAX
    assert process_lock.PROCESS_KEY != 0


def test_namespace_is_not_an_existing_lock_id():
    assert process_lock.NAMESPACE != TRIGGER_ENGINE_LOCK_ID


def test_holds_lock_follows_what_the_listener_set(monkeypatch):
    monkeypatch.setattr(process_lock, "_held", False)
    assert process_lock.holds_lock() is False
    process_lock.set_held(True)
    assert process_lock.holds_lock() is True
    process_lock.set_held(False)
    assert process_lock.holds_lock() is False


def test_a_null_owner_is_alive_without_a_query(sessions):
    made, _ = sessions
    assert process_lock.owner_alive(_row(None)) is True
    assert made == []


def test_an_owner_whose_lock_is_held_is_alive(sessions):
    """CR-009: the check reads pg_locks (no lock of its own is taken): the owner's granted exclusive two-key lock in
    this database."""
    made, outcome = sessions
    outcome["held"] = True
    assert process_lock.owner_alive(_row(77)) is True
    ((statement, params),) = made[0].statements
    assert "pg_locks" in statement and "pg_try_advisory" not in statement
    for condition in (
        "locktype = 'advisory'",
        "objsubid = 2",
        "granted",
        "mode = 'ExclusiveLock'",
        "current_database()",
    ):
        assert condition in statement
    assert params == {"ns": process_lock.NAMESPACE, "owner": 77}
    assert made[0].closed


def test_an_owner_whose_lock_is_free_is_dead(sessions):
    _, outcome = sessions
    outcome["held"] = False
    assert process_lock.owner_alive(_row(77)) is False


def test_this_process_as_owner_runs_the_same_check(sessions):
    made, outcome = sessions
    outcome["held"] = True
    assert process_lock.owner_alive(_row(process_lock.PROCESS_KEY)) is True
    assert made[0].statements[0][1] == {"ns": process_lock.NAMESPACE, "owner": process_lock.PROCESS_KEY}


def test_an_owner_outside_int4_is_dead_without_a_query(sessions):
    made, _ = sessions
    assert process_lock.owner_alive(_row(2**40)) is False
    assert made == []
