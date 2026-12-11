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

"""Storage of the per-project CodeMinions enablement flag (spec "Enablement").

One short sync transaction per call from ``get_session()``; the write is a single upsert on the project key.
"""

from __future__ import annotations

from sqlalchemy import Engine
from sqlalchemy.dialects import postgresql, sqlite
from sqlmodel import select

from codemie.clients.postgres import get_session
from codemie.rest_api.models.codeminions import CodeMinionsProject, utcnow

_P = CodeMinionsProject


class CodeMinionsProjectRepository:
    """Reads and upserts of ``codeminions_projects`` rows. Stateless."""

    def __init__(self, engine: Engine | None = None) -> None:
        # None means the application engine (``get_session`` default); tests pass their own.
        self._engine = engine

    @property
    def engine(self) -> Engine | None:
        return self._engine

    def get(self, project: str) -> CodeMinionsProject | None:
        with get_session(self._engine) as db:
            return db.get(_P, project)

    def list(self) -> list[CodeMinionsProject]:
        with get_session(self._engine) as db:
            return list(db.exec(select(_P).order_by(_P.project)).all())

    def upsert(self, project: str, enabled: bool, updated_by: str) -> CodeMinionsProject:
        """INSERT ON CONFLICT (project) DO UPDATE; returns the stored row."""
        now = utcnow()
        with get_session(self._engine) as db:
            insert = postgresql.insert if db.get_bind().dialect.name == "postgresql" else sqlite.insert
            statement = insert(_P.__table__).values(
                project=project, enabled=enabled, updated_by=updated_by, updated_at=now
            )
            statement = statement.on_conflict_do_update(
                index_elements=["project"],
                set_={"enabled": enabled, "updated_by": updated_by, "updated_at": now},
            )
            db.execute(statement)
            db.commit()
            db.expire_all()
            return db.get(_P, project)
