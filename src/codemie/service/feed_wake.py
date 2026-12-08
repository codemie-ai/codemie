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

"""Opaque wake keys of the conversation live feed and their marking on a database session.

A writer ``mark``s a key on the session whose commit makes something new to read (an event insert marks
``session:<id>``, a decision-state change ``conversation:<id>``); the post-commit hook ``take``s the keys and wakes the
long polls armed on them, in this process and, over NOTIFY, in others. Dependency-free on purpose: core, bridge and
conversation code all import it.
"""

from __future__ import annotations

from collections.abc import Iterable

from sqlalchemy.orm import Session

CHANNEL = "conversation_wake"
"""The one neutral NOTIFY channel for every wake key; the payload names the key."""

_SESSION = "session:"
_CONVERSATION = "conversation:"
_TURN_STOP = "turn-stop:"
_TURN_TEXT = "turn-text:"
WAKE_ALL_KEY = "wake-all"
"""Names an action, not a thing: every listener wakes all its waiters. It has no ``kind:`` prefix; that it never
collides with a ``kind:id`` key is a convention."""
_INFO_KEY = "feed_wake_keys"


def session_key(session_id: str) -> str:
    return f"{_SESSION}{session_id}"


def conversation_key(conversation_id: str) -> str:
    return f"{_CONVERSATION}{conversation_id}"


def turn_stop_key(conversation_id: str) -> str:
    """The key a conversation's running turn waits on for a stop (``turns.request_stop``)."""
    return f"{_TURN_STOP}{conversation_id}"


def turn_text_key(turn_id: str) -> str:
    """The key the live text of a running assistant turn wakes its feed waiters on (local to the owning pod)."""
    return f"{_TURN_TEXT}{turn_id}"


def session_ids(keys: Iterable[str]) -> set[str]:
    """The session ids named by the ``session:`` keys among ``keys``."""
    return {key.removeprefix(_SESSION) for key in keys if key.startswith(_SESSION) and len(key) > len(_SESSION)}


def mark(db: Session, key: str) -> None:
    """Remember ``key`` on the real session for the post-commit wake.

    ``db`` may be the joined wrapper of a ``transactional_session()``; its ``info`` is the real session's.
    """
    db.info.setdefault(_INFO_KEY, set()).add(key)


def take(db: Session) -> set[str]:
    """Pop and return the keys marked on ``db`` since the last call (empty set when none)."""
    return db.info.pop(_INFO_KEY, set())
