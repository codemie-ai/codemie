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

"""Repository for CodeMinions admin bulk operations and per-session outcome items."""

from __future__ import annotations

from collections.abc import Collection, Sequence
from datetime import datetime, timedelta
from typing import Any

from sqlalchemy import Engine, and_, case, delete, exists, func, or_, update
from sqlmodel import select

from codemie.clients.postgres import get_session
from codemie.rest_api.models.codeminions import (
    BINDING_KIND_SESSION,
    BulkItemOutcome,
    BulkOperationStatus,
    CodeMinionsBinding,
    CodeMinionsBulkOperation,
    CodeMinionsBulkOperationItem,
    CodeMinionsSession,
    SessionState,
    _new_id,
    utcnow,
)

_OP = CodeMinionsBulkOperation
_ITEM = CodeMinionsBulkOperationItem
_S = CodeMinionsSession
_B = CodeMinionsBinding
_UNSET: Any = object()
_INSERT_CHUNK_SIZE = 500
DEFAULT_LEASE_TTL_S = 90.0
EXECUTION_TTL_HOURS = 24
_TERMINAL_STATES = (SessionState.STOPPED.value, SessionState.FAILED.value)
_UPDATABLE_ITEM_FIELDS = frozenset(
    {
        "outcome",
        "reason",
        "shutdown_confirmed",
        "retryable",
        "status_snapshot",
        "revoked_snapshot",
    }
)


def _outcome_priority_expr():
    """Unfinished-first ordering: failed -> pending/NULL -> skipped -> completed."""
    return case(
        (_ITEM.outcome == BulkItemOutcome.FAILED, 0),
        (or_(_ITEM.outcome == BulkItemOutcome.PENDING, _ITEM.outcome.is_(None)), 1),
        (_ITEM.outcome == BulkItemOutcome.SKIPPED, 2),
        else_=3,
    )


def _build_item_update_values(entry: dict[str, Any], ts: datetime) -> dict[str, Any]:
    """Build the SQL UPDATE column mapping for a single bulk item entry."""
    values: dict[str, Any] = {"updated_at": ts}
    for key in _UPDATABLE_ITEM_FIELDS:
        if key not in entry:
            continue
        val = entry[key]
        if key == "outcome" and val is not None:
            val = str(val)
        values[key] = val
    return values


def _op_item_exists(allowed_projects: Collection[str] | None, *extra_clauses: Any) -> Any:
    """Correlated EXISTS subquery on bulk items, optionally joined to ``codeminions_sessions`` by project."""
    stmt = select(1).select_from(_ITEM)
    clauses: list[Any] = [_ITEM.operation_id == _OP.id, *extra_clauses]
    if allowed_projects is not None:
        stmt = stmt.join(_S, _S.id == _ITEM.session_id)
        clauses.append(_S.project.in_(allowed_projects))
    return exists(stmt.where(*clauses))


class CodeMinionsBulkRepository:
    """Persist and query admin bulk operations and their per-session items."""

    def __init__(self, engine: Engine | None = None) -> None:
        self._engine = engine

    def supersede_previewed(self, actor_user_id: str, action: str, scope: str) -> int:
        """Delete prior unexecuted ``previewed`` operations for ``(actor_user_id, action, scope)``."""
        with get_session(self._engine) as db:
            old_ids = list(
                db.exec(
                    select(_OP.id).where(
                        _OP.actor_user_id == actor_user_id,
                        _OP.action == action,
                        _OP.scope == scope,
                        _OP.status == BulkOperationStatus.PREVIEWED,
                    )
                ).all()
            )
            if not old_ids:
                return 0
            db.exec(delete(_ITEM).where(_ITEM.operation_id.in_(old_ids)).execution_options(synchronize_session=False))
            result = db.exec(delete(_OP).where(_OP.id.in_(old_ids)).execution_options(synchronize_session=False))
            db.commit()
            return int(result.rowcount or 0)

    def create_operation(  # noqa: PLR0913
        self,
        *,
        actor_user_id: str,
        action: str,
        scope: str,
        eligible_count: int,
        ineligible_count: int,
        items: Sequence[CodeMinionsBulkOperationItem | dict[str, Any]],
        reason: str | None = None,
        expires_at: datetime | None = None,
        operation_id: str | None = None,
        now: datetime | None = None,
    ) -> CodeMinionsBulkOperation:
        """Create a bulk operation and its items in one transaction, chunking large item lists."""
        created_at = now or utcnow()
        op_id = operation_id or _new_id()
        operation = CodeMinionsBulkOperation(
            id=op_id,
            actor_user_id=actor_user_id,
            action=action,
            scope=scope,
            status=BulkOperationStatus.PREVIEWED,
            eligible_count=eligible_count,
            ineligible_count=ineligible_count,
            reason=reason,
            created_at=created_at,
            executed_at=None,
            expires_at=expires_at,
            lease_expires_at=None,
        )
        rows = [self._coerce_item(item, op_id, created_at) for item in items]

        with get_session(self._engine) as db:
            db.add(operation)
            db.flush()
            for start in range(0, len(rows), _INSERT_CHUNK_SIZE):
                chunk = rows[start : start + _INSERT_CHUNK_SIZE]
                db.add_all(chunk)
                db.flush()
            db.commit()
            db.refresh(operation)
            return operation

    def get_operation(self, operation_id: str) -> CodeMinionsBulkOperation | None:
        """Return the bulk operation by id, or None if not found."""
        with get_session(self._engine) as db:
            return db.get(_OP, operation_id)

    def claim_execution(  # noqa: PLR0913
        self,
        operation_id: str,
        actor_user_id: str,
        *,
        reason: str | None = None,
        now: datetime | None = None,
        lease_ttl_s: float = DEFAULT_LEASE_TTL_S,
        execution_ttl_hours: int = EXECUTION_TTL_HOURS,
    ) -> bool:
        """Atomically transition a non-expired ``previewed`` operation to ``executing``.

        Sets ``lease_expires_at`` and extends ``expires_at`` to ``now + execution_ttl_hours``.
        """
        ts = now or utcnow()
        values: dict[str, Any] = {
            "status": BulkOperationStatus.EXECUTING,
            "executed_at": ts,
            "lease_expires_at": ts + timedelta(seconds=lease_ttl_s),
            "expires_at": ts + timedelta(hours=execution_ttl_hours),
        }
        if reason is not None:
            values["reason"] = reason

        statement = (
            update(_OP)
            .where(
                _OP.id == operation_id,
                _OP.actor_user_id == actor_user_id,
                _OP.status == BulkOperationStatus.PREVIEWED,
                or_(_OP.expires_at.is_(None), _OP.expires_at > ts),
            )
            .values(**values)
            .execution_options(synchronize_session=False)
        )
        with get_session(self._engine) as db:
            result = db.exec(statement)
            db.commit()
            return result.rowcount == 1

    def renew_lease(self, operation_id: str, *, lease_expires_at: datetime) -> bool:
        """Refresh ``lease_expires_at`` while the operation is still ``executing``."""
        statement = (
            update(_OP)
            .where(_OP.id == operation_id, _OP.status == BulkOperationStatus.EXECUTING)
            .values(lease_expires_at=lease_expires_at)
            .execution_options(synchronize_session=False)
        )
        with get_session(self._engine) as db:
            result = db.exec(statement)
            db.commit()
            return result.rowcount == 1

    def finish_execution(self, operation_id: str, *, now: datetime | None = None) -> bool:
        """Transition an ``executing`` operation to ``executed`` and clear its lease."""
        ts = now or utcnow()
        statement = (
            update(_OP)
            .where(_OP.id == operation_id, _OP.status == BulkOperationStatus.EXECUTING)
            .values(
                status=BulkOperationStatus.EXECUTED,
                executed_at=func.coalesce(_OP.executed_at, ts),
                lease_expires_at=None,
            )
            .execution_options(synchronize_session=False)
        )
        with get_session(self._engine) as db:
            result = db.exec(statement)
            db.commit()
            return result.rowcount == 1

    def claim_retry(  # noqa: PLR0913
        self,
        operation_id: str,
        actor_user_id: str,
        *,
        reason: str | None = None,
        now: datetime | None = None,
        lease_ttl_s: float = DEFAULT_LEASE_TTL_S,
    ) -> bool:
        """Atomically claim a non-expired ``executed`` (or stale-lease ``executing``) operation for retry."""
        ts = now or utcnow()
        values: dict[str, Any] = {
            "status": BulkOperationStatus.EXECUTING,
            "lease_expires_at": ts + timedelta(seconds=lease_ttl_s),
        }
        if reason is not None:
            values["reason"] = reason

        reclaimable = or_(
            _OP.status == BulkOperationStatus.EXECUTED,
            and_(
                _OP.status == BulkOperationStatus.EXECUTING,
                _OP.lease_expires_at.is_not(None),
                _OP.lease_expires_at <= ts,
            ),
        )
        statement = (
            update(_OP)
            .where(
                _OP.id == operation_id,
                _OP.actor_user_id == actor_user_id,
                reclaimable,
                or_(_OP.expires_at.is_(None), _OP.expires_at > ts),
            )
            .values(**values)
            .execution_options(synchronize_session=False)
        )
        with get_session(self._engine) as db:
            result = db.exec(statement)
            db.commit()
            return result.rowcount == 1

    def reclaim_expired_leases(self, *, now: datetime | None = None) -> int:
        """Transition stale ``executing`` operations whose lease expired back to ``executed``.

        Any unprocessed (``outcome IS NULL``) items on reclaimed operations are marked
        ``pending`` + ``retryable=True`` so operators can inspect and retry them immediately.
        """
        ts = now or utcnow()
        with get_session(self._engine) as db:
            stale_ids = list(
                db.exec(
                    select(_OP.id).where(
                        _OP.status == BulkOperationStatus.EXECUTING,
                        _OP.lease_expires_at.is_not(None),
                        _OP.lease_expires_at <= ts,
                    )
                ).all()
            )
            if not stale_ids:
                return 0
            db.exec(
                update(_ITEM)
                .where(_ITEM.operation_id.in_(stale_ids), _ITEM.outcome.is_(None))
                .values(
                    outcome=BulkItemOutcome.PENDING,
                    reason="lease_expired",
                    retryable=True,
                    updated_at=ts,
                )
                .execution_options(synchronize_session=False)
            )
            result = db.exec(
                update(_OP)
                .where(_OP.id.in_(stale_ids), _OP.status == BulkOperationStatus.EXECUTING)
                .values(status=BulkOperationStatus.EXECUTED, lease_expires_at=None)
                .execution_options(synchronize_session=False)
            )
            db.commit()
            return int(result.rowcount or 0)

    def promote_confirmed_pending_items(self, operation_id: str, *, now: datetime | None = None) -> int:
        """Promote ``pending`` and retryable ``failed`` items of ``operation_id`` whose sessions have positive DB
        evidence matching the operation's action (terminal + no open session binding, plus ``revoked_at IS NOT NULL``
        when ``action == 'revoke'``).

        Executes as a single set-based SQL UPDATE (O(1) statement).
        """
        ts = now or utcnow()
        with get_session(self._engine) as db:
            op_action = db.exec(select(_OP.action).where(_OP.id == operation_id)).first()
            if op_action is None:
                return 0
            has_open_binding = exists().where(
                _B.session_id == _S.id,
                _B.kind == BINDING_KIND_SESSION,
                _B.ended_at.is_(None),
            )
            session_clauses: list[Any] = [
                _S.state.in_(_TERMINAL_STATES),
                ~has_open_binding,
            ]
            if op_action == "revoke":
                session_clauses.append(_S.revoked_at.is_not(None))
            confirmed_sessions = select(_S.id).where(*session_clauses)
            status_subq = select(_S.state).where(_S.id == _ITEM.session_id).scalar_subquery()
            revoked_subq = select(_S.revoked).where(_S.id == _ITEM.session_id).scalar_subquery()
            promotable_outcome = or_(
                _ITEM.outcome == BulkItemOutcome.PENDING,
                and_(_ITEM.outcome == BulkItemOutcome.FAILED, _ITEM.retryable.is_(True)),
            )
            statement = (
                update(_ITEM)
                .where(
                    _ITEM.operation_id == operation_id,
                    promotable_outcome,
                    _ITEM.session_id.in_(confirmed_sessions),
                )
                .values(
                    outcome=BulkItemOutcome.COMPLETED,
                    reason=None,
                    shutdown_confirmed=True,
                    retryable=False,
                    status_snapshot=status_subq,
                    revoked_snapshot=revoked_subq,
                    updated_at=ts,
                )
                .execution_options(synchronize_session=False)
            )
            result = db.exec(statement)
            db.commit()
            return int(result.rowcount or 0)

    def list_active_for_actor(  # noqa: PLR0913
        self,
        actor_user_id: str,
        *,
        now: datetime | None = None,
        active_only: bool = True,
        include_all_scope: bool = True,
        allowed_projects: Collection[str] | None = None,
        limit: int = 10,
    ) -> list[CodeMinionsBulkOperation]:
        """List caller's non-expired non-previewed operations, newest first."""
        if allowed_projects is not None and not allowed_projects:
            return []

        ts = now or utcnow()
        clauses: list[Any] = [
            _OP.actor_user_id == actor_user_id,
            _OP.status != BulkOperationStatus.PREVIEWED,
            or_(_OP.expires_at.is_(None), _OP.expires_at > ts),
        ]
        if not include_all_scope:
            clauses.append(_OP.scope != "all")
        if allowed_projects is not None:
            clauses.append(_op_item_exists(allowed_projects))
        if active_only:
            has_unfinished = _op_item_exists(
                allowed_projects,
                or_(
                    _ITEM.outcome.is_(None),
                    _ITEM.outcome.in_((BulkItemOutcome.PENDING, BulkItemOutcome.FAILED)),
                ),
            )
            clauses.append(or_(_OP.status == BulkOperationStatus.EXECUTING, has_unfinished))

        with get_session(self._engine) as db:
            stmt = select(_OP).where(*clauses).order_by(_OP.created_at.desc(), _OP.id.desc()).limit(limit)
            return list(db.exec(stmt).all())

    def update_item(  # noqa: PLR0913
        self,
        operation_id: str,
        session_id: str,
        *,
        outcome: str | None = _UNSET,
        reason: str | None = _UNSET,
        shutdown_confirmed: bool | None = None,
        retryable: bool | None = None,
        status_snapshot: str | None = _UNSET,
        revoked_snapshot: bool | None = _UNSET,
        now: datetime | None = None,
    ) -> bool:
        """Update a single bulk operation item identified by ``(operation_id, session_id)``."""
        values: dict[str, Any] = {"updated_at": now or utcnow()}
        if outcome is not _UNSET:
            values["outcome"] = str(outcome) if outcome is not None else None
        if reason is not _UNSET:
            values["reason"] = reason
        if shutdown_confirmed is not None:
            values["shutdown_confirmed"] = shutdown_confirmed
        if retryable is not None:
            values["retryable"] = retryable
        if status_snapshot is not _UNSET:
            values["status_snapshot"] = status_snapshot
        if revoked_snapshot is not _UNSET:
            values["revoked_snapshot"] = revoked_snapshot

        statement = (
            update(_ITEM)
            .where(_ITEM.operation_id == operation_id, _ITEM.session_id == session_id)
            .values(**values)
            .execution_options(synchronize_session=False)
        )
        with get_session(self._engine) as db:
            result = db.exec(statement)
            db.commit()
            return result.rowcount == 1

    def update_items(
        self,
        operation_id: str,
        updates: Sequence[dict[str, Any]],
        *,
        now: datetime | None = None,
    ) -> int:
        """Update multiple items of one operation in chunked transactions. Returns rows updated."""
        if not updates:
            return 0
        ts = now or utcnow()
        updated = 0
        for start in range(0, len(updates), _INSERT_CHUNK_SIZE):
            chunk = updates[start : start + _INSERT_CHUNK_SIZE]
            with get_session(self._engine) as db:
                for entry in chunk:
                    statement = (
                        update(_ITEM)
                        .where(_ITEM.operation_id == operation_id, _ITEM.session_id == entry["session_id"])
                        .values(**_build_item_update_values(entry, ts))
                        .execution_options(synchronize_session=False)
                    )
                    updated += db.exec(statement).rowcount
                db.commit()
        return updated

    def list_items(
        self,
        operation_id: str,
        *,
        page: int = 0,
        per_page: int = 100,
        outcome: str | None = None,
        allowed_projects: Collection[str] | None = None,
    ) -> tuple[list[CodeMinionsBulkOperationItem], int]:
        """Return 0-indexed page of items ordered unfinished-first, optionally SQL-scoped to ``allowed_projects``."""
        if allowed_projects is not None and not allowed_projects:
            return [], 0

        clauses: list[Any] = [_ITEM.operation_id == operation_id]
        if outcome is not None:
            if str(outcome) == BulkItemOutcome.PENDING:
                clauses.append(or_(_ITEM.outcome == BulkItemOutcome.PENDING, _ITEM.outcome.is_(None)))
            else:
                clauses.append(_ITEM.outcome == str(outcome))

        count_stmt = select(func.count(_ITEM.id))
        rows_stmt = select(_ITEM)
        if allowed_projects is not None:
            count_stmt = count_stmt.join(_S, _S.id == _ITEM.session_id)
            rows_stmt = rows_stmt.join(_S, _S.id == _ITEM.session_id)
            clauses.append(_S.project.in_(allowed_projects))

        offset = max(page, 0) * per_page
        with get_session(self._engine) as db:
            total = int(db.exec(count_stmt.where(*clauses)).one())
            rows = list(
                db.exec(
                    rows_stmt.where(*clauses)
                    .order_by(_outcome_priority_expr(), _ITEM.session_id.asc(), _ITEM.id.asc())
                    .offset(offset)
                    .limit(per_page)
                ).all()
            )
            return rows, total

    def get_counts(
        self,
        operation_id: str,
        *,
        allowed_projects: Collection[str] | None = None,
    ) -> dict[str, int]:
        """Return outcome counts keyed by ``completed``, ``pending``, ``skipped``, ``failed``.

        Unprocessed rows (``outcome IS NULL``) are counted under ``pending``.
        When ``allowed_projects`` is provided, only items whose session belongs to those projects are counted.
        """
        counts: dict[str, int] = {
            BulkItemOutcome.COMPLETED: 0,
            BulkItemOutcome.PENDING: 0,
            BulkItemOutcome.SKIPPED: 0,
            BulkItemOutcome.FAILED: 0,
        }
        if allowed_projects is not None and not allowed_projects:
            return counts

        bucket = func.coalesce(_ITEM.outcome, BulkItemOutcome.PENDING)
        stmt = select(bucket, func.count(_ITEM.id)).where(_ITEM.operation_id == operation_id)
        if allowed_projects is not None:
            stmt = stmt.join(_S, _S.id == _ITEM.session_id).where(_S.project.in_(allowed_projects))

        with get_session(self._engine) as db:
            rows = db.exec(stmt.group_by(bucket)).all()
            for outcome, count in rows:
                if outcome in counts:
                    counts[outcome] = int(count)
        return counts

    def retryable_items(
        self,
        operation_id: str,
        *,
        allowed_projects: Collection[str] | None = None,
    ) -> list[CodeMinionsBulkOperationItem]:
        """Return items that can be retried: unprocessed (``NULL``), ``pending``, or retryable ``failed``."""
        if allowed_projects is not None and not allowed_projects:
            return []
        clauses: list[Any] = [
            _ITEM.operation_id == operation_id,
            or_(
                _ITEM.outcome.is_(None),
                _ITEM.outcome == BulkItemOutcome.PENDING,
                and_(_ITEM.outcome == BulkItemOutcome.FAILED, _ITEM.retryable.is_(True)),
            ),
        ]
        statement = select(_ITEM)
        if allowed_projects is not None:
            statement = statement.join(_S, _S.id == _ITEM.session_id)
            clauses.append(_S.project.in_(allowed_projects))
        with get_session(self._engine) as db:
            return list(db.exec(statement.where(*clauses).order_by(_ITEM.session_id, _ITEM.id)).all())

    def prune_expired(self, *, now: datetime | None = None, batch_size: int = 500) -> int:
        """Delete operations with ``expires_at <= now`` in bounded batches, returning total operations deleted."""
        ts = now or utcnow()
        total_deleted = 0
        with get_session(self._engine) as db:
            while True:
                expired_ids = list(
                    db.exec(
                        select(_OP.id)
                        .where(_OP.expires_at.is_not(None), _OP.expires_at <= ts)
                        .order_by(_OP.expires_at, _OP.id)
                        .limit(batch_size)
                    ).all()
                )
                if not expired_ids:
                    break
                db.exec(
                    delete(_ITEM)
                    .where(_ITEM.operation_id.in_(expired_ids))
                    .execution_options(synchronize_session=False)
                )
                result = db.exec(
                    delete(_OP).where(_OP.id.in_(expired_ids)).execution_options(synchronize_session=False)
                )
                db.commit()
                total_deleted += result.rowcount
        return total_deleted

    @staticmethod
    def _coerce_item(
        item: CodeMinionsBulkOperationItem | dict[str, Any],
        operation_id: str,
        created_at: datetime,
    ) -> CodeMinionsBulkOperationItem:
        if isinstance(item, CodeMinionsBulkOperationItem):
            item.operation_id = operation_id
            return item
        outcome = item.get("outcome")
        return CodeMinionsBulkOperationItem(
            id=item.get("id") or _new_id(),
            operation_id=operation_id,
            session_id=item["session_id"],
            eligible=bool(item.get("eligible", False)),
            outcome=str(outcome) if outcome is not None else None,
            reason=item.get("reason"),
            shutdown_confirmed=bool(item.get("shutdown_confirmed", False)),
            retryable=bool(item.get("retryable", False)),
            status_snapshot=item.get("status_snapshot"),
            revoked_snapshot=item.get("revoked_snapshot"),
            updated_at=item.get("updated_at") or created_at,
        )
