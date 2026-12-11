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

"""Done markers of CodeMinion turn-end steps, one row per (session, turn index).

``mark`` is ``INSERT ... ON CONFLICT (session_id, turn_index) DO NOTHING``, so a second mark of the same turn leaves the
first row. Each call is one short sync transaction on the engine it was given (the application engine by default).
"""

from __future__ import annotations

from collections.abc import Collection

from sqlalchemy import Engine, func, select
from sqlalchemy.dialects import postgresql, sqlite

from codemie.clients.postgres import get_session
from codemie.rest_api.models.codeminions import CodeMinionsTurnEnd, utcnow

_T = CodeMinionsTurnEnd


class CodeMinionsTurnEndRepository:
    """Read and write turn-end done markers. Stateless."""

    def __init__(self, engine: Engine | None = None) -> None:
        self._engine = engine

    def is_done(self, session_id: str, turn_index: int) -> bool:
        with get_session(self._engine) as db:
            return db.get(_T, (session_id, turn_index)) is not None

    def done_turns(self, session_id: str) -> set[int]:
        """The turn indexes of the session whose turn end is done."""
        with get_session(self._engine) as db:
            return set(db.exec(select(_T.turn_index).where(_T.session_id == session_id)).scalars().all())

    def done_counts(self, session_ids: Collection[str]) -> dict[str, int]:
        """How many turn ends are done per session of ``session_ids`` (absent: none), in ONE query."""
        if not session_ids:
            return {}
        statement = select(_T.session_id, func.count()).where(_T.session_id.in_(list(session_ids)))
        with get_session(self._engine) as db:
            return dict(db.exec(statement.group_by(_T.session_id)).all())

    def mark(self, session_id: str, turn_index: int) -> None:
        """Record the turn's turn end as done; a turn already marked keeps its row."""
        with get_session(self._engine) as db:
            dialect = postgresql if db.get_bind().dialect.name == "postgresql" else sqlite
            statement = dialect.insert(_T.__table__).values(
                session_id=session_id, turn_index=turn_index, done_at=utcnow()
            )
            db.execute(statement.on_conflict_do_nothing(index_elements=["session_id", "turn_index"]))
            db.commit()
