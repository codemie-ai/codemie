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

"""One copy writer per conversation (S1-4c C6, C12).

``ConversationLock.acquire(conversation_id)`` is a context manager yielding True when this caller holds the
conversation, False when another holder has it (the caller then skips it; another conversation never waits). On
PostgreSQL it is a non-blocking session-level advisory lock on the two-int4 key from ``history_lock_key``, held on one
pooled connection until the block exits. SQLite has no such primitive and runs one process, so ``NoConversationLock``
always yields True. ``conversation_lock_for(engine)`` picks the implementation once, by dialect.
"""

from __future__ import annotations

import hashlib
from collections.abc import Iterator
from contextlib import contextmanager

from codemie.utils.leader_lock import LeaderLockContext

_NAMESPACE = "codeminions-conversation:"


def history_lock_key(conversation_id: str) -> tuple[int, int]:
    """A stable two-part int4 advisory key for a conversation.

    The two-argument lock space is separate from the single-argument one; the namespace prefix keeps these keys apart
    from the datasource job locks, which hash a bare id the same way. ``hash()`` is salted per process, so it is not
    used.
    """
    digest = hashlib.blake2b(f"{_NAMESPACE}{conversation_id}".encode(), digest_size=8).digest()
    return (
        int.from_bytes(digest[:4], "big", signed=True),
        int.from_bytes(digest[4:], "big", signed=True),
    )


class ConversationLock:
    """PostgreSQL advisory lock per conversation; satisfies ``ConversationLockPort``."""

    def __init__(self, engine=None):
        self._engine = engine

    @contextmanager
    def acquire(self, conversation_id: str) -> Iterator[bool]:
        with LeaderLockContext(lock_key=history_lock_key(conversation_id), engine=self._engine) as lock:
            yield lock.acquired


class NoConversationLock:
    """SQLite: one process runs one pass, so every caller holds the conversation."""

    @contextmanager
    def acquire(self, conversation_id: str) -> Iterator[bool]:  # noqa: ARG002  # protocol method signature
        yield True


def conversation_lock_for(engine) -> ConversationLock | NoConversationLock:
    """The lock for ``engine``'s dialect: advisory on PostgreSQL, a no-op elsewhere."""
    if engine.dialect.name == "postgresql":
        return ConversationLock(engine)
    return NoConversationLock()
