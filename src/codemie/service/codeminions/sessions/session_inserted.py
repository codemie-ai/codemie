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

"""The session inserted slot (EPMCDME-17754 AR-2).

Called with (conversation_id, session_id), blocking, right after a start in a conversation wrote its session and
first ``user.message``. The bridge fills it at registration with its second turn claim, so the core imports nothing of
the bridge.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Protocol

from codemie.configs.logger import logger

SessionInserted = Callable[[str, str], None]
_session_inserted: SessionInserted | None = None


class InsertedSession(Protocol):
    id: str
    conversation_id: str | None


def set_session_inserted_hook(fn: SessionInserted) -> None:
    """Fill the slot called right after a conversation's session is inserted (the bridge does, at registration)."""
    global _session_inserted  # noqa: PLW0603  # one slot per process, filled by the bridge
    _session_inserted = fn


def after_insert(session: InsertedSession) -> None:
    """Run the session inserted slot for a session in a conversation; skipped when the slot is unset or the session
    has no conversation. A failure is logged (session id, error type) and never fails the start."""
    hook = _session_inserted
    if hook is None or session.conversation_id is None:
        return
    try:
        hook(session.conversation_id, session.id)
    except Exception as exc:  # noqa: BLE001 - the session is written; the start goes on
        logger.warning(f"CodeMinions session {session.id} inserted hook failed: {type(exc).__name__}")
