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

import hashlib
from datetime import datetime, timedelta, UTC
from collections.abc import Collection
from typing import Any, List, Optional
from collections.abc import Callable

from sqlalchemy import (
    BigInteger,
    ColumnElement,
    DateTime,
    Text,
    and_,
    case,
    cast,
    func,
    insert,
    literal,
    or_,
    select,
    text,
    update,
)
from sqlalchemy.dialects.postgresql import ARRAY, JSONB
from sqlmodel import Session

from codemie.clients.postgres import PostgresClient
from codemie.rest_api.models.scheduler_run import SchedulerRun

# Namespace for the two-argument pg_advisory_xact_lock taken per scheduler when creating a manual run.
# Two-argument advisory keys are a separate key space from the single-argument locks
# (TRIGGER_ENGINE_LOCK_ID in triggers/node_controller.py, activity purge in rest_api/main.py) and from
# datasource_lock_key (triggers/job_lock.py, which uses a derived 64-bit pair); keep this value distinct from
# any other registered namespace.
SCHEDULER_RUN_LOCK_NS = 1_357_924_681

_RUNNING_RUN_CONFLICT = "Scheduler is already running"

_RUNS = SchedulerRun.__table__

# input_data may be SQL NULL or a JSON null (SQLAlchemy stores None in a JSONB column as JSON null),
# neither of which jsonb_set or `?` can work on; treat anything that is not an object as empty.
_INPUT = case(
    (func.jsonb_typeof(_RUNS.c.input_data) == "object", _RUNS.c.input_data),
    else_=cast(literal("{}"), JSONB),
)
_CLAIMED = _INPUT.has_key("claimedAt")
_UNCLAIMED = ~_CLAIMED


def _scheduler_lock_hash(scheduler_id: str) -> int:
    """Stable signed 32-bit hash (built-in hash() is salted per process, so pods would not contend)."""
    digest = hashlib.blake2b(str(scheduler_id).encode("utf-8"), digest_size=4).digest()
    return int.from_bytes(digest, "big", signed=True)


class SchedulerRunRepository:
    """Data access for scheduler run records."""

    @staticmethod
    def _get_engine():
        return PostgresClient.get_engine()

    def create(self, run: SchedulerRun) -> SchedulerRun:
        with Session(self._get_engine()) as session:
            session.add(run)
            session.commit()
            session.refresh(run)
            return run

    def update(self, run_id: str, fields: dict[str, Any]) -> None:
        with Session(self._get_engine()) as session:
            # Row lock: a concurrent stale sweep cannot interleave between the status check and the write.
            run = session.get(SchedulerRun, run_id, with_for_update=True)
            if run is None:
                return
            if "status" in fields and run.status != "running":
                # A stale sweep already closed this run; a late actor result (any status) must not overwrite it.
                return
            for key, value in fields.items():
                setattr(run, key, value)
            session.add(run)
            session.commit()

    def get_by_id(self, run_id: str) -> Optional[SchedulerRun]:
        with Session(self._get_engine()) as session:
            run = session.get(SchedulerRun, run_id)
            if run is not None:
                # Eagerly load JSONB columns before session closes
                _ = run.logs, run.input_data, run.result_data, run.error_data, run.metrics
            return run

    def list_runs(
        self,
        scheduler_id: Optional[str] = None,
        status: Optional[List[str]] = None,
        search: Optional[str] = None,
        date_from: Optional[datetime] = None,
        date_to: Optional[datetime] = None,
        sort_direction: str = "desc",
        page: int = 0,
        per_page: int = 10,
    ) -> tuple[list[SchedulerRun], int]:
        conditions = ["sr.scheduler_id IS NOT NULL"]
        params: dict[str, Any] = {}

        if scheduler_id:
            conditions.append("sr.scheduler_id = :scheduler_id")
            params["scheduler_id"] = scheduler_id
        if status:
            placeholders = ", ".join(f":status_{i}" for i in range(len(status)))
            conditions.append(f"sr.status IN ({placeholders})")
            for i, s in enumerate(status):
                params[f"status_{i}"] = s
        if date_from:
            conditions.append("sr.started_at >= :date_from")
            params["date_from"] = date_from
        if date_to:
            conditions.append("sr.started_at <= :date_to")
            params["date_to"] = date_to
        if search:
            conditions.append(
                "(sr.execution_id ILIKE :search OR sr.conversation_id ILIKE :search "
                "OR sr.resource_execution_id ILIKE :search)"
            )
            params["search"] = f"%{search}%"

        where = "WHERE " + " AND ".join(conditions)
        order = "ASC" if sort_direction.lower() == "asc" else "DESC"
        # CR-002: keep count_params separate from row_params to avoid unknown bind-param error
        count_params = dict(params)
        row_params = {**params, "limit": per_page, "offset": page * per_page}

        count_sql = text(f"SELECT COUNT(*) FROM codemie.scheduler_runs sr {where}")
        rows_sql = text(
            f"SELECT * FROM codemie.scheduler_runs sr {where} "
            f"ORDER BY sr.started_at {order} "
            f"LIMIT :limit OFFSET :offset"
        )

        # CR-001: use self._get_engine() — SchedulerRun has no get_engine() class method
        with self._get_engine().connect() as conn:
            total = conn.execute(count_sql.bindparams(**count_params)).scalar_one()
            rows = conn.execute(rows_sql.bindparams(**row_params)).mappings().all()

        runs = [SchedulerRun(**dict(row)) for row in rows]
        return runs, total

    def get_stats(
        self,
        scheduler_id: Optional[str] = None,
        status: Optional[List[str]] = None,
        resource_type: Optional[str] = None,
        resource_id: Optional[str] = None,
        date_from: Optional[datetime] = None,
        date_to: Optional[datetime] = None,
    ) -> dict[str, Any]:
        conditions = ["sr.scheduler_id IS NOT NULL"]
        params: dict[str, Any] = {}

        if scheduler_id:
            conditions.append("sr.scheduler_id = :scheduler_id")
            params["scheduler_id"] = scheduler_id
        # CR-004: apply status, resource_type, resource_id filters
        if status:
            placeholders = ", ".join(f":status_{i}" for i in range(len(status)))
            conditions.append(f"sr.status IN ({placeholders})")
            for i, s in enumerate(status):
                params[f"status_{i}"] = s
        # resource_type and resource_id live in settings.credential_values JSONB — require join
        if resource_type:
            conditions.append(
                "EXISTS (SELECT 1 FROM jsonb_array_elements(s.credential_values::jsonb) cv "
                "WHERE cv->>'key' = 'resource_type' AND lower(cv->>'value') = lower(:resource_type))"
            )
            params["resource_type"] = resource_type
        if resource_id:
            conditions.append(
                "EXISTS (SELECT 1 FROM jsonb_array_elements(s.credential_values::jsonb) cv "
                "WHERE cv->>'key' = 'resource_id' AND cv->>'value' = :resource_id)"
            )
            params["resource_id"] = resource_id
        if date_from:
            conditions.append("sr.started_at >= :date_from")
            params["date_from"] = date_from
        if date_to:
            conditions.append("sr.started_at <= :date_to")
            params["date_to"] = date_to

        settings_join = "LEFT JOIN codemie.settings s ON s.id = sr.scheduler_id"
        where = "WHERE " + " AND ".join(conditions)

        sql = text(
            f"""
            SELECT
                COUNT(*) AS total,
                COUNT(*) FILTER (WHERE sr.status = 'completed') AS completed,
                COUNT(*) FILTER (WHERE sr.status = 'failed') AS failed,
                COUNT(*) FILTER (WHERE sr.status = 'running') AS running,
                COUNT(*) FILTER (WHERE sr.status = 'cancelled') AS cancelled,
                AVG(sr.duration_ms) FILTER (WHERE sr.duration_ms IS NOT NULL
                    AND sr.status IN ('completed', 'failed')) AS avg_duration_ms
            FROM codemie.scheduler_runs sr
            {settings_join}
            {where}
            """
        )

        # CR-001: use self._get_engine() — SchedulerRun has no get_engine() class method
        with self._get_engine().connect() as conn:
            row = conn.execute(sql.bindparams(**params)).mappings().one()

        completed = row["completed"] or 0
        failed = row["failed"] or 0
        denominator = completed + failed
        success_rate = round(completed / denominator * 100, 2) if denominator > 0 else 0.0

        return {
            "total": row["total"] or 0,
            "completed": completed,
            "failed": failed,
            "running": row["running"] or 0,
            "cancelled": row["cancelled"] or 0,
            "successRate": success_rate,
            "averageDurationMs": float(row["avg_duration_ms"] or 0),
        }

    def delete_run(self, run_id: str) -> str | None:
        """Atomically delete a non-running run. Returns 'not_found' or 'running' on guard failure."""
        with self._get_engine().connect() as conn:
            result = conn.execute(
                text("DELETE FROM codemie.scheduler_runs WHERE id = :run_id AND status != 'running'"),
                {"run_id": run_id},
            )
            conn.commit()
            if result.rowcount == 0:
                # Distinguish not-found from status-conflict
                exists = conn.execute(
                    text("SELECT 1 FROM codemie.scheduler_runs WHERE id = :run_id"),
                    {"run_id": run_id},
                ).scalar()
                return "running" if exists else "not_found"
        return None

    def create_run_guarded(
        self, run: SchedulerRun, extra_conflict: Callable[[], str | None] | None = None
    ) -> str | None:
        """Insert a manual or scheduled run unless one is running. Returns a conflict message, or None after insert.

        A per-scheduler transaction-level advisory lock serialises concurrent requests, so the running-run
        check and the insert cannot interleave across pods.
        """
        with self._get_engine().begin() as conn:
            conn.execute(
                select(func.pg_advisory_xact_lock(SCHEDULER_RUN_LOCK_NS, _scheduler_lock_hash(run.scheduler_id)))
            )
            running = conn.execute(
                select(_RUNS.c.id).where(_RUNS.c.scheduler_id == run.scheduler_id, _RUNS.c.status == "running").limit(1)
            ).scalar()
            if running:
                return _RUNNING_RUN_CONFLICT
            if extra_conflict is not None and (message := extra_conflict()):
                return message
            conn.execute(insert(_RUNS).values(**run.model_dump()))
        return None

    def list_unclaimed_manual_runs(self) -> list[SchedulerRun]:
        stmt = (
            select(_RUNS)
            .where(_RUNS.c.status == "running", _RUNS.c.trigger == "manual", _UNCLAIMED)
            .order_by(_RUNS.c.started_at)
        )
        with self._get_engine().connect() as conn:
            rows = conn.execute(stmt).mappings().all()
        return [SchedulerRun(**dict(row)) for row in rows]

    def claim_manual_run(self, run_id: str, now: datetime) -> bool:
        """Atomically mark a manual run as claimed. True only for the single caller that wins."""
        claimed_at = func.to_jsonb(cast(now.isoformat(), Text))
        stmt = (
            update(_RUNS)
            .where(_RUNS.c.id == run_id, _RUNS.c.status == "running", _UNCLAIMED)
            .values(
                input_data=func.jsonb_set(_INPUT, cast(literal("{claimedAt}"), ARRAY(Text)), claimed_at),
                started_at=now,
            )
        )
        with self._get_engine().begin() as conn:
            return conn.execute(stmt).rowcount == 1

    def _fail_running(self, condition: ColumnElement[bool], message: str) -> int:
        """Mark matching `running` rows `failed` (never `cancelled`) with a Stale error. Returns rows updated."""
        now = datetime.now(UTC)
        elapsed_seconds = func.extract("epoch", cast(literal(now), DateTime) - _RUNS.c.started_at)
        stmt = (
            update(_RUNS)
            .where(_RUNS.c.status == "running", condition)
            .values(
                status="failed",
                finished_at=now,
                duration_ms=cast(elapsed_seconds * 1000, BigInteger),
                error_data={"type": "Stale", "message": message},
            )
        )
        with self._get_engine().begin() as conn:
            return conn.execute(stmt).rowcount

    def list_interrupted_runs_of_active_workflows(self, in_flight_ids: Collection[str] = ()) -> list[SchedulerRun]:
        """Runs the previous leader left running whose linked workflow execution is still active.

        An active execution (not started, in progress or recovering) goes on in another pod after a pod loss, so the
        run is not interrupted: the new leader reattaches tracking instead of failing it. Only recovery-managed root
        executions qualify (no parent, non-null recovery generation, as in `WorkflowExecution.list_managed_roots`):
        any other execution has no replacement runner, so its run stays interrupted.
        """
        from codemie.core.workflow_models.workflow_execution import (
            ACTIVE_STATUSES,
            WorkflowExecution,
            WorkflowExecutionStatusEnum,
        )

        executions = WorkflowExecution.__table__
        active = [*ACTIVE_STATUSES, WorkflowExecutionStatusEnum.NOT_STARTED]
        stmt = (
            select(_RUNS)
            .join(executions, executions.c.execution_id == _RUNS.c.resource_execution_id)
            .where(
                _RUNS.c.status == "running",
                or_(_RUNS.c.trigger == "scheduled", _CLAIMED),
                executions.c.overall_status.in_(active),
                executions.c.parent_execution_id.is_(None),
                executions.c.recovery_generation.is_not(None),
            )
        )
        if in_flight_ids:
            stmt = stmt.where(_RUNS.c.id.notin_(in_flight_ids))
        with self._get_engine().connect() as conn:
            rows = conn.execute(stmt).mappings().all()
        return [SchedulerRun(**dict(row)) for row in rows]

    def fail_interrupted_runs(self, in_flight_ids: Collection[str] = ()) -> int:
        """On leadership start: fail scheduled and claimed runs the previous leader left running.

        Rows in `in_flight_ids` still execute in this process and are left alone.
        """
        condition = or_(_RUNS.c.trigger == "scheduled", _CLAIMED)
        if in_flight_ids:
            condition = and_(condition, _RUNS.c.id.notin_(in_flight_ids))
        return self._fail_running(condition, "Interrupted by trigger engine restart")

    def fail_stale_unclaimed(self, older_than_seconds: int, now: datetime | None = None) -> int:
        """Fail manual runs nobody claimed within the timeout."""
        cutoff = (now or datetime.now(UTC)) - timedelta(seconds=older_than_seconds)
        return self._fail_running(
            and_(_RUNS.c.trigger == "manual", _UNCLAIMED, _RUNS.c.started_at < cutoff),
            "not picked up by trigger engine",
        )

    def fail_overlong(self, older_than_seconds: int, now: datetime | None = None) -> int:
        """Fail any run still running past the max duration."""
        cutoff = (now or datetime.now(UTC)) - timedelta(seconds=older_than_seconds)
        return self._fail_running(_RUNS.c.started_at < cutoff, "exceeded max run duration")

    def get_logs_page(self, run_id: str, page: int = 0, per_page: int = 50) -> tuple[list[dict[str, Any]], int]:
        run = self.get_by_id(run_id)
        if run is None or not run.logs:
            return [], 0
        total = len(run.logs)
        start = page * per_page
        return run.logs[start : start + per_page], total
