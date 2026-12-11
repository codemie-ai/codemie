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

from __future__ import annotations

from collections.abc import Iterable
from typing import TYPE_CHECKING
from uuid import uuid4

from sqlalchemy.exc import IntegrityError
from sqlmodel import Session, select

from codemie.configs.llm_config import ModelStatus
from codemie.repository.sql_insert import dialect_insert
from codemie.rest_api.models.llm_model_status import LLMModelStatus

if TYPE_CHECKING:
    from codemie.rest_api.security.user import User


class LLMModelStatusRepository:
    """Repository for persisted LLM model status overrides."""

    @staticmethod
    def get_all(session: Session) -> list[LLMModelStatus]:
        return list(session.exec(select(LLMModelStatus)).all())

    @staticmethod
    def get_by_base_name(session: Session, base_name: str) -> LLMModelStatus | None:
        return session.exec(select(LLMModelStatus).where(LLMModelStatus.base_name == base_name)).first()

    @staticmethod
    def upsert(
        session: Session,
        base_name: str,
        status: str,
        admin_id: str,
        admin_name: str,
    ) -> LLMModelStatus:
        existing = session.exec(select(LLMModelStatus).where(LLMModelStatus.base_name == base_name)).first()

        if existing is None:
            model_status = LLMModelStatus(
                base_name=base_name,
                status=status,
                updated_by_id=admin_id,
                updated_by_name=admin_name,
            )
            session.add(model_status)
            try:
                session.commit()
            except IntegrityError:
                # Concurrency backstop: two first-time PUTs for the same base_name can both see
                # existing is None and both attempt to insert; the loser hits the unique
                # constraint on base_name. Roll back and retry as an update instead of leaking
                # an uncaught IntegrityError as a 500.
                session.rollback()
                existing = session.exec(select(LLMModelStatus).where(LLMModelStatus.base_name == base_name)).first()
                if existing is None:
                    raise
                existing.status = status
                existing.updated_by_id = admin_id
                existing.updated_by_name = admin_name
                session.add(existing)
                session.commit()
                session.refresh(existing)
                return existing
            session.refresh(model_status)
            return model_status

        existing.status = status
        existing.updated_by_id = admin_id
        existing.updated_by_name = admin_name
        session.add(existing)
        session.commit()
        session.refresh(existing)
        return existing

    @staticmethod
    def ensure_row(session: Session, base_name: str) -> None:
        """Insert an ``enabled`` row for ``base_name`` unless one exists. Does not commit."""
        session.execute(
            dialect_insert(session, LLMModelStatus.__table__)
            .values(id=uuid4(), base_name=base_name, status=ModelStatus.ENABLED.value)
            .on_conflict_do_nothing(index_elements=["base_name"])
        )

    @staticmethod
    def lock_rows(session: Session, base_names: Iterable[str]) -> dict[str, LLMModelStatus | None]:
        """Lock the rows for ``base_names`` (``SELECT ... FOR UPDATE``) in sorted order. Does not commit.

        Lock order: every transaction calls :meth:`ensure_row` for all its names, sorted, before its first
        ``lock_rows``, then locks in sorted order. That way a transaction never waits on another one's
        uncommitted insert while already holding a lock. Missing names map to ``None``.
        """
        names = sorted(set(base_names))
        rows: dict[str, LLMModelStatus | None] = dict.fromkeys(names)
        if not names:
            return rows
        statement = (
            select(LLMModelStatus)
            .where(LLMModelStatus.base_name.in_(names))
            .order_by(LLMModelStatus.base_name)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
        for row in session.exec(statement).all():
            rows[row.base_name] = row
        return rows

    @staticmethod
    def set_status_locked(session: Session, row: LLMModelStatus, status: ModelStatus, user: User) -> None:
        """Set the status on an already locked row and record who did it. Does not commit."""
        row.status = status.value
        row.updated_by_id = user.id
        row.updated_by_name = user.name
        session.add(row)


llm_model_status_repository = LLMModelStatusRepository()
