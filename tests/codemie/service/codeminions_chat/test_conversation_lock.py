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

"""The conversation lock: one copy writer per conversation (S1-4c C6, C12).

Pool size check (recorded for the Task 6 requirement). The lock holds one pooled connection for as long as it is held,
and the copy runs inside `asyncio.to_thread` one conversation at a time, so a copying pod holds at most:
the reconcile leader lock (1, `async_leader_lock`) + this conversation lock (1) + the history save session (1). That
is 2 connections beyond the leader lock. Pool numbers (`clients/postgres.py`, `configs/config.py`): the application
engine has `PG_POOL_SIZE=10` and `PG_MAX_OVERFLOW=10` in the first process (20 connections), and 2 + 10 = 12 in a
forked worker. 3 of 12 is the worst case for the copy path, so the copy cannot starve the pool; the lock therefore uses
the shared engine and needs no dedicated one.
"""

from __future__ import annotations

from types import SimpleNamespace

from sqlalchemy import create_engine

from codemie.service.codeminions_chat import conversation_lock as module
from codemie.service.codeminions_chat.conversation_lock import (
    ConversationLock,
    NoConversationLock,
    history_lock_key,
    conversation_lock_for,
)

INT4 = 2**31


def test_sqlite_lock_is_noop():
    lock = conversation_lock_for(create_engine("sqlite://"))

    assert isinstance(lock, NoConversationLock)
    with lock.acquire("c-1") as first, lock.acquire("c-1") as second:
        assert first is True
        assert second is True


def test_postgres_engine_gets_the_advisory_lock():
    engine = SimpleNamespace(dialect=SimpleNamespace(name="postgresql"))

    lock = conversation_lock_for(engine)

    assert isinstance(lock, ConversationLock)


def test_key_is_two_stable_int4_and_differs_per_conversation():
    key = history_lock_key("c-1")

    assert key == history_lock_key("c-1")
    assert len(key) == 2
    assert all(-INT4 <= part < INT4 for part in key)
    assert key != history_lock_key("c-2")


def test_acquire_yields_whether_the_lock_was_taken(monkeypatch):
    seen = []

    class FakeContext:
        def __init__(self, *, lock_key, engine):
            seen.append((lock_key, engine))
            self.acquired = lock_key == history_lock_key("free")

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            seen.append("released")
            return False

    monkeypatch.setattr(module, "LeaderLockContext", FakeContext)
    engine = object()
    lock = ConversationLock(engine)

    with lock.acquire("free") as taken:
        assert taken is True
    with lock.acquire("busy") as taken:
        assert taken is False

    assert seen == [
        (history_lock_key("free"), engine),
        "released",
        (history_lock_key("busy"), engine),
        "released",
    ]
