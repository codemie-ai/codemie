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

"""The Clear columns of a CodeMinion session row (``reset_epoch``, ``reset_seq``, ``reset_owed``):
the reads an input makes, each in a short transaction on named columns only (never the whole row, so a
concurrent step write is not overwritten). The Clear itself is written by the CodeMinion clear participant
(``codeminions_chat/clear_participant.py``) inside the core's one transaction; delivery acts on ``reset_owed``
(``pending_reset``).

The deadlines here (``RESET_DEADLINE_S``, ``AGENT_START_DEADLINE_S``) only end a wait for an answer that may never come;
which answer settles a reset or a start is decided by ids and the epoch (``pending_reset``), never by comparing clocks.
``db_now`` is the one "now" they are compared with, because the stamps are written by the database.
"""

from __future__ import annotations

from datetime import UTC, datetime

from sqlalchemy import Engine, func
from sqlmodel import Session, select

from codemie.clients.postgres import get_session
from codemie.rest_api.models.codeminions import CodeMinionsSession, CodeMinionsSessionEvent

_S = CodeMinionsSession
_E = CodeMinionsSessionEvent
# Seconds from the first ``session.reset`` row of an epoch within which a busy host's refusal is retried; past it the
# held inputs fail (``pending_reset``).
RESET_DEADLINE_S = 45
# How long an accepted ``session.agent`` may wait for its ``agent.start`` (or turn end): past it the hold on the
# inputs is released (the session stays ``agent_due``) so a lost event cannot hold the chat for good. A hang guard, not
# a correctness rule (a late ``agent.start ready`` still settles by id): it must outlast the host's load timeout
# (``LOAD_TIMEOUT`` 400 s in ``session_host.handler``), within which the host may still answer.
AGENT_START_DEADLINE_S = 420
# ``reset_owed`` (what delivery reads): the host owes a ``session.reset`` and then the ``session.agent``, or only the
# ``session.agent`` (the reset is confirmed). None: nothing is owed.
OWED_RESET = "reset"
OWED_START = "start"


def newest_ordinal(db: Session, session_id: str) -> int:
    """The newest event ordinal of the session (0 for none), read through ``db``."""
    newest: int | None = db.exec(select(func.max(_E.ordinal)).where(_E.session_id == session_id)).first()
    return newest or 0


def db_now(db: Session) -> datetime:
    """The database's clock now, UTC-aware: the one "now" every stamp-vs-now compare reads, because the stamps are
    written by the database too (UTC, via ``core.lease.db_now``), never by a pod's clock."""
    moment: datetime = db.exec(select(func.now())).one()
    return moment.astimezone(UTC) if moment.tzinfo else moment.replace(tzinfo=UTC)


class ResetStore:
    """Reads and writes the ``reset_*`` columns of a session. ``engine`` None is the application engine."""

    def __init__(self, engine: Engine | None = None) -> None:
        self._engine = engine

    def epoch(self, session_id: str) -> int:
        """The session's ``reset_epoch`` (0 for none, or for no such session), read under the same row lock Clear
        takes (one short transaction): a prompt sent while Clear holds the lock waits for Clear to finish and receives
        the new epoch instead of racing to 409 ``stale_after_reset``."""
        with get_session(self._engine) as db:
            return self.epoch_locked(db, session_id)

    @staticmethod
    def epoch_locked(db: Session, session_id: str) -> int:
        """In the caller's transaction ``db``: the session's ``reset_epoch``, read under the row lock (``FOR UPDATE``),
        so an input that checks it cannot interleave with a Clear (which takes the same lock): either it is written
        before the Clear, or it sees the epoch that Clear bumped."""
        row = db.exec(select(_S.reset_epoch).where(_S.id == session_id).with_for_update()).first()
        return row or 0
