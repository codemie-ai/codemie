# Copyright 2026 EPAM Systems, Inc. (“EPAM”)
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

"""Runtime contract findings: the table, the atomic write and the readers (EPMCDME-16507)."""

from datetime import datetime
from typing import Any
from uuid import uuid4

from sqlalchemy import UniqueConstraint, func, literal, update as sql_update
from sqlalchemy.dialects.postgresql import JSONB, insert as pg_insert
from sqlmodel import Column
from sqlmodel import Field as SQLField
from sqlmodel import Session, select

from codemie.core.workflow_models.workflow_execution import WorkflowExecution
from codemie.rest_api.models.base import BaseModelWithSQLSupport
from codemie.workflows.exceptions import MAX_FINDINGS_PER_EXECUTION


class WorkflowExecutionStateFinding(BaseModelWithSQLSupport, table=True):
    """A runtime contract finding. Identity is (execution_id, state_id, iteration_key, check, field).

    ``execution_state_id`` records the latest attempt that produced the finding; it is not part of the identity
    because a retried node gets a new execution-state row per attempt.
    """

    __tablename__ = "workflow_execution_state_findings"
    __table_args__ = (
        UniqueConstraint(
            "execution_id", "state_id", "iteration_key", "check", "field", name="uq_wf_state_finding_identity"
        ),
    )

    execution_id: str = SQLField(index=True)
    execution_state_id: str = SQLField(index=True)
    state_id: str
    iteration_key: str
    check: str
    field: str
    expected: str | None = None
    actual: str | None = None
    mode: str
    message: str
    provenance: dict[str, Any] | None = SQLField(
        default=None, sa_column=Column(JSONB(none_as_null=True), nullable=True)
    )

    @classmethod
    def build_insert(cls, *, execution_id: str, **fields: Any):
        """The capped INSERT ... SELECT ... ON CONFLICT DO NOTHING RETURNING id statement for one finding."""
        table = cls.__table__
        now = datetime.now()
        saved_rows = (
            select(func.count()).select_from(table).where(table.c.execution_id == execution_id).scalar_subquery()
        )
        values = {
            "id": str(uuid4()),
            "date": now,
            "update_date": now,
            "execution_id": execution_id,
            **fields,
        }
        columns = list(values)
        source = select(
            *[literal(value, type_=table.c[name].type).label(name) for name, value in values.items()]
        ).where(saved_rows < MAX_FINDINGS_PER_EXECUTION)
        return (
            pg_insert(table)
            .from_select(columns, source)
            .on_conflict_do_nothing(constraint="uq_wf_state_finding_identity")
            .returning(table.c.id)
        )

    @classmethod
    def add_finding(  # noqa: PLR0913
        cls,
        *,
        execution_id: str,
        execution_state_id: str,
        state_id: str,
        iteration_key: str,
        check: str,
        field: str,
        expected: str | None,
        actual: str | None,
        mode: str,
        message: str,
        provenance: dict[str, Any] | None = None,
    ) -> str:
        """Record a finding once per identity, in one transaction. Returns "stored", "duplicate", "dropped" or
        "no_execution".

        0. The execution row is locked FOR KEY SHARE; if it is gone (deleted), nothing is written: "no_execution".
        1. INSERT ... ON CONFLICT DO NOTHING RETURNING id, inserting only while the execution has fewer than
           MAX_FINDINGS_PER_EXECUTION saved rows (the cap is part of the same statement).
        2. Row returned: new and saved; ``findings_total`` is raised by a SQL expression (never read-modify-write).
        3. No row returned: if the identity exists it is a retry duplicate; the row is overwritten with the latest
           attempt (``execution_state_id`` and the payload, which can differ after a resume with an edited config)
           and ``findings_total`` is left alone. Otherwise it is a new finding over the cap and only
           ``findings_total`` is raised.

        Known limit: a retried over-cap finding is not stored, so it cannot be recognised and counts again.
        """
        insert = cls.build_insert(
            execution_id=execution_id,
            execution_state_id=execution_state_id,
            state_id=state_id,
            iteration_key=iteration_key,
            check=check,
            field=field,
            expected=expected,
            actual=actual,
            mode=mode,
            message=message,
            provenance=provenance,
        )
        table = cls.__table__
        increment = (
            sql_update(WorkflowExecution)
            .where(WorkflowExecution.execution_id == execution_id)
            .values(findings_total=WorkflowExecution.findings_total + 1)
        )

        with Session(cls.get_engine()) as session:
            # Pairs with the FOR UPDATE in WorkflowExecution._delete_executions_cascade: a delete either waits for
            # this finding to commit (and then removes it) or finishes first (and the finding is not written).
            parent = session.exec(
                select(WorkflowExecution.id)
                .where(WorkflowExecution.execution_id == execution_id)
                .with_for_update(key_share=True)
            ).first()
            if parent is None:
                return "no_execution"
            if session.exec(insert).first() is not None:
                outcome = "stored"
            else:
                exists = session.exec(
                    select(table.c.id).where(
                        table.c.execution_id == execution_id,
                        table.c.state_id == state_id,
                        table.c.iteration_key == iteration_key,
                        table.c.check == check,
                        table.c.field == field,
                    )
                ).first()
                if exists is not None:
                    session.exec(
                        sql_update(table)
                        .where(table.c.id == exists)
                        .values(
                            execution_state_id=execution_state_id,
                            expected=expected,
                            actual=actual,
                            mode=mode,
                            message=message,
                            provenance=provenance,
                            update_date=datetime.now(),
                        )
                    )
                    session.commit()
                    return "duplicate"
                outcome = "dropped"
            session.exec(increment)
            session.commit()
        return outcome

    @classmethod
    def _snapshot_session(cls) -> Session:
        """A session whose statements all read one snapshot, so ``findings_total`` never trails the rows it counts.

        add_finding raises the total and writes the row in one transaction; reading them in two READ COMMITTED
        statements could see the row without the total.
        """
        session = Session(cls.get_engine())
        session.connection(execution_options={"isolation_level": "REPEATABLE READ"})
        return session

    @classmethod
    def load_with_total(cls, execution_id: str) -> tuple[int, list["WorkflowExecutionStateFinding"]]:
        """The execution's ``findings_total`` and its finding rows, read in one snapshot."""
        with cls._snapshot_session() as session:
            total = session.exec(
                select(WorkflowExecution.findings_total).where(WorkflowExecution.execution_id == execution_id)
            ).first()
            query = select(cls).where(cls.execution_id == execution_id).order_by(cls.date, cls.id)
            return total or 0, list(session.exec(query).all())

    @classmethod
    def totals_and_counts(cls, execution_ids: list[str]) -> dict[str, tuple[int, int]]:
        """``(findings_total, saved rows)`` per execution, read in one snapshot with one grouped count."""
        if not execution_ids:
            return {}
        column = cls.execution_id
        with cls._snapshot_session() as session:
            totals = session.exec(
                select(WorkflowExecution.execution_id, WorkflowExecution.findings_total).where(
                    WorkflowExecution.execution_id.in_(execution_ids)
                )
            ).all()
            counts = dict(
                session.exec(select(column, func.count()).where(column.in_(execution_ids)).group_by(column)).all()
            )
        return {execution_id: (total or 0, counts.get(execution_id, 0)) for execution_id, total in totals}
